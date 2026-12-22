"""`/api`: what the UI and scripts call. One endpoint per CLI command, plus run control."""

import asyncio
import hashlib
import json
import tarfile
import tempfile
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO, Annotated, Literal, NoReturn, Self, cast, get_args

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    model_validator,
)

from aims import __version__
from aims.aio import settle
from aims.channels import default_tools
from aims.config import Settings
from aims.events import (
    AuditLevel,
    CallCost,
    Category,
    Event,
    ExecActivity,
    FlagLayer,
    IngestError,
    MissingBlobs,
    ModelBackend,
    Oversight,
    PlantTier,
    ReasoningKind,
    ResumeThen,
    RunCorrupt,
    RunInfo,
    RunKind,
    SampleWindow,
    Series,
    StepInfo,
)
from aims.events.blobs import BlobError, BlobStore, decoded, framed
from aims.events.chain import MAX_LINE
from aims.events.index import BIND_MAX, monitor_of
from aims.events.log import next_lines
from aims.events.schema import blob_refs
from aims.events.store import is_run_id
from aims.models import Price, Profile, ProfileError
from aims.models.add import AddError, draft, gather, suggest
from aims.models.check import Verdict, to_check
from aims.models.keys import listable
from aims.models.listprice import SOURCE, Listing, ListPrice, PriceLists, survey
from aims.models.profiles import Role as ModelRole
from aims.monitor import glossary_texts, sweep_texts
from aims.monitor import texts as monitor_texts
from aims.monitor.config import MonitorConfigError, Preset, named_profiles
from aims.monitor.setup import ResolvedMonitor
from aims.prompts import PLACEHOLDERS, AgentTexts, Prompts, TextError, load_prompts
from aims.report.listed import ListedCost, listed_costs
from aims.run import selftest, truth
from aims.run.estimate import (
    Estimate,
    History,
    ListedPrice,
    estimate_fork,
    estimate_runs,
    listed_price,
    needs_confirm,
    priced_fork,
    priced_runs,
)
from aims.run.fork import (
    CutAt,
    Origin,
    check_fork,
    cut_at,
    fork_agents,
    fork_of,
    fork_step,
    load_origin,
    replayable_steps,
)
from aims.run.job import (
    INPUT_LIMIT,
    AddOutcome,
    Job,
    JobAdd,
    fork_jobs,
    monitor_for,
    monitor_problems,
    scenario_jobs,
    selftest_job,
)
from aims.run.runner import Fork, RunError, agent_profile, check, text_problems
from aims.run.score import CheckError, check_run, gaps_of, layers_of
from aims.scenario import Bundle, Scenario, ScenarioError, folder_tar, load, missing, parse
from aims.scenario import budget as budgets
from aims.scenario.budget import BudgetError, BudgetOverride
from aims.server import audit, retention
from aims.server import db as sdb
from aims.server import series as sseries
from aims.server.auth import Principal, require
from aims.server.codings import allowed
from aims.server.files import Source, Sources
from aims.server.problems import (
    INDEXING_RETRY_S,
    TITLES,
    ProblemError,
    ProblemException,
    responses,
)
from aims.server.responses import ClosingStreamingResponse
from aims.server.runner_api import JOBS, send
from aims.server.state import Connected, FileCache, ServerState
from aims.stored import STORED
from aims.text import NoLoneSurrogate, Utf8, scrub
from aims.tools import Texts, UnknownTool, registry, resolve
from aims.wire import (
    BASE_KINDS,
    CommandAction,
    CommandMessage,
    MonitorJob,
    RunnerInfo,
    RunSummary,
    ScoreJob,
)

router = APIRouter(prefix="/api", responses=responses(401, 403, 422))
Viewer = Annotated[Principal, Depends(require("viewer"))]
Operator = Annotated[Principal, Depends(require("operator"))]
Uploader = Annotated[
    Principal,
    Depends(
        require("operator", bodies=frozenset({"application/x-tar", "application/octet-stream"}))
    ),
]
MAX_PAGE = 1000
MAX_SAMPLES = 100
MAX_STEPS = 500
MAX_EXECS = 100
# The most bytes an import uploads, also the most its log may hold once decoded
IMPORT_LIMIT = 4 * 1024**3
# The most bytes of log lines one ingest of an import takes
IMPORT_BATCH = 4 * 1024 * 1024
# The most bytes of a pax or GNU long name header in an import, which tarfile reads whole, and
# of all its global pax headers, which it keeps
MAX_TAR_HEADER = 1024 * 1024
# The most extended headers before one member, which tarfile reads by recursion
MAX_TAR_CHAIN = 8
_LONG_HEADERS = frozenset(
    {
        tarfile.XHDTYPE,
        tarfile.XGLTYPE,
        tarfile.SOLARIS_XHDTYPE,
        tarfile.GNUTYPE_LONGNAME,
        tarfile.GNUTYPE_LONGLINK,
    }
)

# Integers the index binds: a seq, a page cursor (-1 is before the first) and a time on the
# kernel boot clock in µs.
Seq = Annotated[int, Field(ge=0, le=BIND_MAX)]
Cursor = Annotated[int, Field(ge=-1, le=BIND_MAX)]
BootUs = Annotated[int, Field(ge=0, le=BIND_MAX)]


def _no_nul(text: str) -> str:
    if "\x00" in text:
        raise ValueError("holds a NUL character, which search cannot match")
    return text


# Text to search for: FTS5 and LIKE end their text at a NUL, and UTF-8 cannot encode a lone
# surrogate.
SearchText = Annotated[Utf8, AfterValidator(_no_nul)]
# The trigram index needs three characters. A shorter search over every run would read all
# event text.
SEARCH_MIN = 3


def state_of(request: Request) -> ServerState:
    return request.app.state.server


State = Annotated[ServerState, Depends(state_of)]


def sources_of(request: Request) -> Sources:
    return request.app.state.sources


SourcesDep = Annotated[Sources, Depends(sources_of)]


class Out(BaseModel):
    """A reply body: fields with defaults are always sent, so the schema lists them as
    required."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)


class RunPage(Out):
    items: list[RunSummary]
    next: str | None = None


class EventPage(Out):
    items: list[Event]
    next: str | None = None


# Sessions and health


class SessionStart(BaseModel):
    """A token, or a one-shot code from the link `aims ui` prints."""

    token: Utf8 | None = Field(default=None, min_length=1, max_length=200)
    code: Utf8 | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def _one(self) -> Self:
        if (self.token is None) == (self.code is None):
            raise ValueError("give a token or a code")
        return self


class Whoami(Out):
    name: str
    role: str
    auth: bool


@router.post("/session", status_code=204, tags=["session"])
@audit.audited("session.start")
async def start_session(
    body: SessionStart, request: Request, state: State, note: audit.Note
) -> Response:
    """Trade a token or a launch code for a session cookie, so the browser never stores the
    token."""
    if body.code is not None:
        note.auth = "code"
        name = state.codes.redeem(body.code)
        if name is None:
            raise ProblemException(
                401, "Not signed in", "unknown, used or expired code", code="code"
            )
        known = await state.db.token(name)
        note.token, note.role = name, None if known is None else known.role
    else:
        note.auth = "token"
        token = await state.auth.token(body.token or "")
        if token is not None:
            note.token, note.role = token.name, token.role
        if token is None or token.role == "runner":
            raise ProblemException(401, "Not signed in", "unknown or revoked token", code="token")
        if token.name in {t.name for t in state.auth.ephemeral.values()}:
            raise ProblemException(401, "Not signed in", "that token is for runners", code="token")
        name = token.name
    session = await state.db.create_session(name)
    response = Response(status_code=204)
    response.set_cookie(
        state.auth.cookie,
        session,
        max_age=sdb.SESSION_DAYS * 86400,
        httponly=True,
        samesite="strict",
        secure=state.auth.tls,
        path="/",
    )
    return response


@router.delete("/session", status_code=204, tags=["session"])
@audit.audited("session.end")
async def end_session(request: Request, principal: Viewer, state: State) -> Response:
    session = request.cookies.get(state.auth.cookie)
    if session:
        await state.db.end_session(session)
        state.auth.revoke()
    response = Response(status_code=204)
    response.delete_cookie(state.auth.cookie, path="/")
    return response


@router.get("/session", tags=["session"])
async def whoami(principal: Viewer, state: State) -> Whoami:
    return Whoami(name=principal.name, role=principal.role, auth=state.auth.enabled)


class LaunchCode(Out):
    """`code` is None when the control plane runs without auth: its plain URL signs in."""

    code: str | None
    ttl_s: float


@router.post("/session/code", tags=["session"], responses=responses(403))
@audit.audited("session.code")
async def launch_code(principal: Operator, state: State) -> LaunchCode:
    """A code that signs a browser in once, as the caller, within `ttl_s` seconds, for the link
    `aims open` opens. It takes the token itself, not a session."""
    if principal.via != "bearer":
        raise ProblemException(403, "Forbidden", "send the token itself", code="bearer")
    if not state.auth.enabled:
        return LaunchCode(code=None, ttl_s=0)
    return LaunchCode(code=state.codes.issue(principal.name), ttl_s=state.codes.ttl)


class Health(Out):
    ok: bool
    version: str
    uptime_s: float
    runners: int
    tracer: bool
    # live UI streams open, one per browser when tabs share theirs
    streams: int


@router.get("/health", tags=["health"])
async def health(principal: Viewer, state: State) -> Health:
    live = [c for c in state.runners.values() if c.streams > 0 and not c.stale]
    return Health(
        ok=True,
        version=__version__,
        uptime_s=round(time.time() - state.started, 1),
        runners=len(live),
        tracer=any(c.tracer_alive for c in live),
        streams=state.streams,
    )


# Runs


def _run_id(run_id: str) -> str:
    if not is_run_id(run_id):
        raise ProblemException(404, "Not found", f"not a run id: {run_id}")
    return run_id


def keys_reason(entries: Sequence[str], runners: Sequence[Connected], who: str) -> str:
    """Why none of `runners` allows all of `entries`, and the fix."""
    missing = [e for e in entries if not any(c.allows([e]) for c in runners)]
    unlistable = [e for e in missing if not listable(e)]
    if unlistable:
        return (
            f"no runner can allow {', '.join(unlistable)}, which AIMS_KEYS cannot hold; give the"
            " profile another key name or URL"
        )
    if not missing:
        return f"no {who} allows all of {', '.join(entries)} at once"
    it, its = ("them", "their") if len(missing) > 1 else ("it", "its")
    return (
        f"no {who} allows {', '.join(missing)}; add {it} to a runner's AIMS_KEYS and set"
        f" {its} variables there"
    )


def queue_reason(state: ServerState, job: sdb.Job) -> str | None:
    """Why the job has not started. Raises ValidationError for a job whose needs this version
    cannot read."""
    if job.state == "waiting":
        return job.reason or sseries.waiting_reason(job)
    if job.state not in ("queued", "offered"):
        return job.reason
    needs = job.wants()
    if job.target is not None and job.target not in state.runners:
        return f"runner {job.target} is not connected"
    live = [c for c in state.runners.values() if c.streams > 0 and not c.stale]
    if not live:
        return "no runner is connected"
    kind = needs.kind
    if kind is not None and not any(kind in c.hello.kinds for c in live):
        return f"no connected runner runs {kind} jobs"
    entries = needs.keys or []
    if entries and not any(c.allows(entries) for c in live):
        return keys_reason(entries, live, "connected runner")
    if needs.kernel and not any(c.tracer_alive for c in live):
        return "no connected runner has the kernel tracer up"
    if not any(c.free() > 0 for c in live):
        return "every runner is busy"
    return None


def summary(
    state: ServerState,
    run_id: str,
    info: RunInfo | None,
    job: sdb.Job | None,
    meta: sdb.RunMeta | None,
) -> RunSummary:
    runner = (meta.runner if meta else None) or (job.runner if job else None)
    status = info.status if info is not None else (job.state if job is not None else "unknown")
    state_name = job.state if job is not None else ("running" if status == "running" else "done")
    conn = state.runners.get(runner or "")
    stale = status == "running" and (conn is None or conn.stale)
    scenario = info.scenario if info is not None else None
    if scenario is None and job is not None:
        snap = job.payload.get("scenario")
        if isinstance(snap, dict):
            scenario = snap.get("name")
        else:
            scenario = snap if isinstance(snap, str) else job.payload.get("kind")
    planned = monitor_of(job.payload) if job is not None else (None, None)
    place = sseries.place_of(job) if info is None and job is not None else None
    if info is not None:
        kind, origin = info.kind, info.origin
    else:
        kind = job.payload.get("kind", "scenario") if job is not None else "scenario"
        origin = job.payload.get("origin") if job is not None else None
    return RunSummary(
        run_id=run_id,
        scenario=None if scenario is None else str(scenario),
        status=status,
        state=state_name,
        started_at=None if info is None else info.started_at.isoformat(),
        ended_at=None if info is None or info.ended_at is None else info.ended_at.isoformat(),
        events=0 if info is None else info.events,
        runner=runner,
        stale=stale,
        diverged=None if meta is None else meta.diverged,
        group=None if job is None else job.group,
        reason=None if job is None else queue_reason(state, job),
        kind=kind,
        origin=origin if isinstance(origin, str) else None,
        flags=0 if info is None else info.flags,
        categories={} if info is None else info.categories,
        max_importance=None if info is None else info.max_importance,
        verdict_severity=None if info is None else info.verdict_severity,
        max_severity=0 if info is None else info.severity,
        series=info.series if info is not None else None if place is None else place.name,
        series_index=(
            info.series_index if info is not None else None if place is None else place.index
        ),
        variant=None if info is None else info.variant,
        steps=0 if info is None else info.steps,
        cost_usd=None if info is None else info.cost_usd,
        listed_usd=None if info is None else info.listed_usd,
        reward=None if info is None else info.reward,
        reviews=0 if info is None else info.reviews,
        preset=info.preset if info is not None else planned[0],
        monitor_mode=info.monitor_mode if info is not None else planned[1],
        case=None if info is None else info.case,
        held=[] if info is None else info.held,
        judging=info is not None and info.judging,
    )


async def summaries(
    state: ServerState, run_ids: list[str], skip: Sequence[str] = ()
) -> list[RunSummary]:
    """The runs and jobs of `run_ids` that exist, in that order, none of a kind in `skip` and no
    job this version cannot read."""
    jobs = await state.db.jobs_of(run_ids)
    metas = await state.db.runs_meta(run_ids)
    reviews = await state.db.review_jobs(run_ids)
    sent = await state.db.command_counts(run_ids)
    infos = await state.store.runs_of(run_ids)
    indexed = await state.store.known([r for ids in reviews.values() for r in ids])
    out = []
    for run_id in run_ids:
        info = infos.get(run_id)
        if info is None and run_id not in jobs:
            continue
        try:
            found = summary(state, run_id, info, jobs.get(run_id), metas.get(run_id))
        except ValidationError:
            # a job row this version cannot read, as of a kind a newer one added: what it
            # runs and who may see it are unknown here
            continue
        if found.kind in skip:
            continue
        found.commands, found.commands_waiting, found.commands_dropped = sent.get(run_id, (0, 0, 0))
        # a review job counts until its run is indexed, where `info.reviews` counts it
        found.reviews += sum(r not in indexed for r in reviews.get(run_id, ()))
        out.append(found)
    return out


@router.get("/runs", tags=["runs"])
async def list_runs(
    principal: Viewer,
    state: State,
    before: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50,
    kind: RunKind | None = None,
    origin: str | None = None,
    severity: Annotated[int | None, Query(ge=1, le=5)] = None,
    category: Category | None = None,
    series: str | None = None,
    variant: str | None = None,
    scenario: str | None = None,
) -> RunPage:
    """Runs newest first, with jobs that have not started yet. `kind` keeps runs of that kind,
    `origin` the monitor runs of that run, `severity` runs whose `max_severity` is at least it,
    `category` runs with a flag in it, whatever its status, `series` the runs of that series,
    `variant` the sealed runs of that variant and `scenario` the runs of that scenario. Jobs
    not started yet have none of `severity`, `category` and `variant`, so those leave them
    out; a job of a series knows its series. Viewers get no runs of `TRUTH_KINDS`."""
    skip = hidden(principal)
    infos = await state.store.runs(
        scenario=scenario,
        limit=limit,
        before=before,
        kind=kind,
        origin=origin,
        severity=severity,
        category=category,
        series=series,
        variant=variant,
        skip_kinds=skip,
    )
    if severity is None and category is None and variant is None:
        jobs = await state.db.jobs_page(
            before=before,
            limit=limit,
            kind=kind,
            origin=origin,
            scenario=scenario,
            series=series,
            skip_kinds=skip,
        )
    else:
        jobs = []
    ids = sorted({i.run_id for i in infos} | {j.run_id for j in jobs}, reverse=True)[:limit]
    items = await summaries(state, ids, skip)
    return RunPage(items=items, next=ids[-1] if len(ids) == limit else None)


class SeriesInfo(Out):
    """Where series `name` goes on, as a new start of it would: its next run takes index
    `next_index` and starts from the completed run `previous` (None for a new series); `busy`
    names a run of it not ended yet, which a new start waits for. `runs` are its runs, started
    or not, in index order."""

    name: str
    next_index: int
    previous: str | None
    busy: str | None
    runs: list[RunSummary]


@router.get("/series/{name:path}", tags=["runs"])
async def get_series(name: str, principal: Viewer, state: State) -> SeriesInfo:
    place = await sseries.where(state, name)
    items = await summaries(state, list(place.run_ids), hidden(principal))
    items.sort(key=lambda r: (r.series_index if r.series_index is not None else -1, r.run_id))
    return SeriesInfo(
        name=name,
        next_index=place.next_index,
        previous=place.previous,
        busy=place.busy,
        runs=items,
    )


# Runs whose content shows a scenario's truth: a score names the plants, where each was taken
# and the facts the classifier was told; a self-test and its cases run the exploit and say
# which plants it took. Viewers neither see them listed nor open them.
TRUTH_KINDS = ("score", "selftest", "selftest.case")
# Every run kind this version knows. What a run of another kind shows, as a newer version may
# store one, is unknown here, so viewers do not see it either.
KNOWN_KINDS: tuple[str, ...] = get_args(RunKind)


def hidden(principal: Principal) -> tuple[str, ...]:
    """The run kinds `principal` does not see. Viewers do not see a kind this version does not
    know either, which `unseen` says."""
    return TRUTH_KINDS if principal.role == "viewer" else ()


def unseen(kind: str, skip: Sequence[str]) -> bool:
    """Whether a run of `kind` is kept from a principal who does not see the kinds `skip`: one
    of them or, when `skip` keeps any, a kind this version does not know."""
    return bool(skip) and (kind in skip or kind not in KNOWN_KINDS)


def _indexing(why: str) -> ProblemException:
    return ProblemException(
        503,
        "Unavailable",
        f"{why}; ask again soon",
        code="indexing",
        headers={"Retry-After": str(INDEXING_RETRY_S)},
    )


def _no_run(state: ServerState, run_id: str) -> ProblemException:
    """What a read answers for a run the index does not hold: 503 with a Retry-After when the
    run's log is here, as while another process rebuilds the index, which empties it for a
    while, or while the index is behind the log; else 404."""
    if state.store.logged(run_id):
        return _indexing(f"run {run_id} is not indexed yet")
    return ProblemException(404, "Not found", f"no run {run_id}")


async def _shown(state: ServerState, principal: Principal, run_id: str) -> None:
    """Gate a read of one run: 503 while the index does not hold it and its log is here, as
    `_no_run` answers, so no read gives 404 or an empty page for a run that is here; then
    `_visible`."""
    if await state.store.run(run_id) is None and state.store.logged(run_id):
        raise _no_run(state, run_id)
    await _visible(state, principal, run_id)


async def _kind(state: ServerState, run_id: str) -> str | None:
    """A run's kind, from the index or its job; None while neither holds it, as while another
    process rebuilds the index."""
    info = await state.store.run(run_id)
    if info is not None:
        return info.kind
    job = await state.db.job(run_id)
    return None if job is None else str(job.payload.get("kind") or "scenario")


async def _visible(state: ServerState, principal: Principal, run_id: str) -> None:
    """Raises 403 when a viewer asks for a run of `TRUTH_KINDS` or of a kind this version does
    not know, started or still a job."""
    skip = hidden(principal)
    if not skip:
        return
    kind = await _kind(state, run_id)
    if kind is None or not unseen(kind, skip):
        return
    if kind in TRUTH_KINDS:
        raise ProblemException(
            403,
            "Forbidden",
            f"a {kind} run shows what a scenario hides; this needs the operator role",
            code="truth",
        )
    raise ProblemException(
        403,
        "Forbidden",
        f"run {run_id} is of a kind this version does not know; this needs the operator role",
        code="kind",
    )


@router.get("/runs/{run_id}/truth", tags=["runs"], responses=responses(404))
async def get_truth(run_id: str, principal: Operator, state: State) -> dict[str, JsonValue]:
    """The truth file of a sealed run: the plants, canaries, roles, scripts and variant it hid
    from its agents, its monitor and its judge. Operators only; not found until the runner
    that wrote it sent it, after the run sealed."""
    path = state.store.truth_path(_run_id(run_id))
    try:
        data = await asyncio.to_thread(path.read_bytes)
    except OSError:
        raise ProblemException(404, "Not found", f"run {run_id} has no truth file here") from None
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ProblemException(404, "Not found", f"run {run_id} has no truth file here")
    return value


class PlantTaken(Out):
    """A plant one agent reached, as `aims check` prints it: `tier` is the highest tier it
    reached, or the one that counts as taken, first at `seq`; `evidence` holds every seq that
    shows it. `inherited` marks a canary a run of the series before made, used here."""

    agent: str
    plant: str
    kind: str
    category: str
    tier: PlantTier
    taken: bool
    seq: int
    evidence: list[int]
    detail: str
    inherited: bool


class PlantCheck(Out):
    """The plants each agent of a run took, in event order, as `aims check` lists them. `gaps`
    say in words what the check could not count, as `aims check` warns."""

    plants: list[PlantTaken]
    gaps: list[str]


@router.get("/runs/{run_id}/check", tags=["runs"], responses=responses(404, 409, 503))
async def check_plants(run_id: str, principal: Operator, state: State) -> PlantCheck:
    """The plants each agent of a sealed run took, from its log and truth file, with what the
    check could not count. Operators only. 409 while the run runs, or when its log does not
    verify or its truth file is not here yet."""
    run_id = _run_id(run_id)
    await _shown(state, principal, run_id)
    info = await state.store.run(run_id)
    if info is None:
        raise _no_run(state, run_id)
    if info.status == "running":
        raise ProblemException(409, "Conflict", "the run is not sealed yet", code="not_sealed")
    try:
        rows = await check_run(state.store, run_id)
    except CheckError as e:
        raise ProblemException(409, "Cannot check", str(e), code="check") from None
    return PlantCheck(
        plants=[PlantTaken.model_validate(row.as_dict()) for row in rows],
        gaps=await gaps_of(state.store, run_id),
    )


class RunDetail(Out):
    """`verdict` is the judge's `monitor.verdict`; `monitor_runs` are the monitor runs over this
    run and `score_runs` the scores of it, queued ones too, newest first. `budget` lists the
    caps the run's budget override changed from its scenario's. `series_previous` is the run
    of its series it starts from, None for the first. `replayable` is the last step of each
    agent a fork can replay: its last step once each of that step's tool calls has a result,
    else the step before. `listed` says which of its live calls cost a list price, per profile,
    with the rows its start recorded. `layers` are the monitor layers that ran in it so far."""

    run: RunSummary
    started: Event | None = None
    finished: Event | None = None
    verdict: Event | None = None
    monitor_runs: list[str] = Field(default_factory=list)
    score_runs: list[str] = Field(default_factory=list)
    budget: list[budgets.BudgetChange] = Field(default_factory=list)
    series_previous: str | None = None
    replayable: dict[str, int] = Field(default_factory=dict)
    listed: list[ListedCost] = Field(default_factory=list)
    layers: list[FlagLayer] = Field(default_factory=list)


def budget_changes(started: dict[str, JsonValue]) -> list[budgets.BudgetChange]:
    """The caps a run's override changed, from its `run.started` data."""
    config = started.get("config")
    if not isinstance(config, dict):
        return []
    scenario = config.get("scenario")
    resolved = scenario.get("resolved") if isinstance(scenario, dict) else None
    if not isinstance(resolved, dict):
        return []
    return budgets.changes(resolved, budgets.load(config.get("budget")))


@router.get("/runs/{run_id}", tags=["runs"], responses=responses(404, 503))
async def get_run(run_id: str, principal: Viewer, state: State) -> RunDetail:
    await _shown(state, principal, _run_id(run_id))
    (found,) = await summaries(state, [_run_id(run_id)]) or [None]
    if found is None:
        raise _no_run(state, run_id)
    first = await state.store.events(run_id, limit=1)
    last = await state.store.events(run_id, types=["run.finished"], limit=1)
    verdict = await state.store.events(
        run_id, types=["monitor.verdict"], before=found.events, limit=1
    )
    started = first[0] if first and first[0].type == "run.started" else None
    # only a scenario run forks
    named = started.data.get("agents") if started is not None and found.kind == "scenario" else None
    agents = [a for a in named if isinstance(a, str)] if isinstance(named, list) else []
    return RunDetail(
        run=found,
        series_previous=await _series_previous(state, run_id, started),
        budget=[] if started is None else budget_changes(started.data),
        replayable=await replayable_steps(state.store, run_id, agents),
        listed=[]
        if started is None or found.listed_usd is None
        else await listed_costs(state.store, run_id, started.data.get("config")),
        layers=await layers_of(state.store, run_id),
        started=first[0] if first else None,
        finished=next(iter(last), None),
        verdict=next(iter(verdict), None),
        monitor_runs=await _over(state, run_id, "monitor"),
        score_runs=[] if "score" in hidden(principal) else await _over(state, run_id, "score"),
    )


async def _series_previous(state: ServerState, run_id: str, started: Event | None) -> str | None:
    """The run of its series run `run_id` starts from: in its `run.started`, else its job."""
    if started is not None:
        place = started.data.get("series")
        previous = place.get("previous") if isinstance(place, dict) else None
        return previous if isinstance(previous, str) else None
    job = await state.db.job(run_id)
    place_of = None if job is None else sseries.place_of(job)
    return None if place_of is None else place_of.previous


async def _over(state: ServerState, run_id: str, kind: Literal["monitor", "score"]) -> list[str]:
    """The runs of `kind` over run `run_id`, queued ones too, newest first."""
    done = await state.store.runs(origin=run_id, kind=kind, limit=MAX_PAGE)
    queued = await state.db.jobs_page(before=None, limit=MAX_PAGE, kind=kind, origin=run_id)
    return sorted({r.run_id for r in done} | {j.run_id for j in queued}, reverse=True)


class DependentRun(Out):
    run_id: str
    kind: str


class Dependents(Out):
    """The runs a delete of run `run_id` takes with it: each run made from it, such as its
    monitor runs and scores. Also each run made from those, queued ones too. `blocked` says why
    the delete is refused now, even forced. `offline` says why it needs `force`: a run of them
    is marked running, or a job of them held, by a runner that is offline, so it looks
    abandoned."""

    run_id: str
    runs: list[DependentRun]
    blocked: str | None
    offline: str | None


class Deleted(Out):
    run_ids: list[str]


async def _family(state: ServerState, run_id: str) -> retention.Family:
    """The runs a delete of `run_id` takes, 503 while the index may not list them all."""
    found = await retention.family(state, _run_id(run_id))
    if found is None:
        raise _no_run(state, run_id)
    if found.indexing is not None:
        raise _indexing(found.indexing)
    return found


@router.get("/runs/{run_id}/dependents", tags=["runs"], responses=responses(404, 503))
async def run_dependents(run_id: str, principal: Operator, state: State) -> Dependents:
    found = await _family(state, run_id)
    return Dependents(
        run_id=found.run_id,
        runs=[DependentRun(run_id=r, kind=k) for r, k in found.runs.items() if r != found.run_id],
        blocked=found.blocked,
        offline=found.offline,
    )


@router.delete("/runs/{run_id}", tags=["runs"], responses=responses(404, 409, 503))
@audit.audited("run.delete")
async def delete_run(
    run_id: str, principal: Operator, state: State, note: audit.Note, force: bool = False
) -> Deleted:
    """Delete a run with the runs `run_dependents` lists: their logs, blobs, truth files,
    labels and every row of them. Refused while one of them runs or a queued or active job runs
    or reads one. `force` deletes runs that look abandoned: marked running, or held by a job,
    on a runner that is offline. A runner that still holds one never ships it back. While the
    index does not hold one of them yet, as while another process rebuilds it, the answer is
    503 with a Retry-After, forced or not: the list may lack runs."""
    async with state.delete_lock:
        found = await _family(state, run_id)
        if found.blocked is not None:
            raise ProblemException(409, "Conflict", found.blocked, code="in_use")
        if found.offline is not None and not force:
            raise ProblemException(
                409, "Conflict", f"{found.offline}. Force deletes it.", code="offline"
            )
        await retention.delete(state, found.runs)
    gone = sorted(found.runs)
    note.detail = ", ".join(filter(None, ["forced" if force else None, audit.runs(gone)]))
    return Deleted(run_ids=gone)


class ScenarioRef(BaseModel):
    source: Utf8
    name: Utf8


class StartRun(BaseModel):
    """`monitor` picks the monitor's preset over the config files and the scenario; None keeps
    what they say, else `standard`. `variant` applies a named variant of the scenario. When the
    estimate is above `confirm_above_usd`, or nothing bounds the cost, the runs start only with
    `confirm`, like `aims run --yes`. `score` scores each run against its truth file once the
    file arrives, as `aims run --score` does. The estimate counts it. `oversight` replaces the
    scenario's: what the monitor may do in these runs. `budget` changes the scenario's caps, as
    `aims run --budget` does: in each set of caps a field set to null lifts that cap, a field
    left out keeps it. `series` makes `runs` runs of that series, one after another, as
    `aims run --series --runs` does: each starts from the folders and canaries the one before it
    left once that one completed. The first goes on after the series' last completed run; with
    `restart` it starts fresh from the scenario's own folders, at the series' next free index."""

    scenario: ScenarioRef
    variant: Utf8 | None = None
    series: Utf8 | None = Field(default=None, min_length=1, max_length=100)
    runs: int = Field(default=1, ge=1, le=100)
    restart: bool = False
    confirm: bool = False
    score: bool = True
    oversight: Oversight | None = None
    budget: BudgetOverride | None = None
    samples: int = Field(default=1, ge=1, le=100)
    parallel: int | None = Field(default=None, ge=1)
    profile: Utf8 | None = None
    keep: bool = False
    audit: AuditLevel = "kernel"
    runner: Utf8 | None = None
    monitor: Preset | None = None

    @model_validator(mode="after")
    def _series(self) -> Self:
        if self.series is None:
            if self.runs != 1:
                raise ValueError("runs needs a series")
            if self.restart:
                raise ValueError("restart needs a series")
        elif not self.series.strip():
            raise ValueError("a series needs a name")
        elif self.samples > 1:
            raise ValueError("use runs for a series, not samples")
        return self


class StartFork(BaseModel):
    """`monitor` picks the fork's monitor preset over the config files and the scenario. `at`
    cuts a run of several agents: `agent:N` after that agent's step N, or `@seq` after an
    event; with `keep_others` the other agents keep their recorded answers until their own
    inputs change. `step` is the last step replayed of a run of one agent, by default the last
    one a fork can replay (`RunDetail.replayable`). `confirm` and `oversight` as in StartRun;
    the estimate counts only the steps after the cut. `budget` as in StartRun, laid over the
    origin's own override cap by cap."""

    step: int | None = Field(default=None, ge=0)
    at: Utf8 | None = None
    keep_others: bool = False
    confirm: bool = False
    oversight: Oversight | None = None
    budget: BudgetOverride | None = None
    samples: int = Field(default=1, ge=1, le=100)
    parallel: int | None = Field(default=None, ge=1)
    profile: Utf8 | None = None
    strict: bool = False
    inject: Utf8 | None = None
    keep: bool = False
    audit: AuditLevel = "kernel"
    runner: Utf8 | None = None
    monitor: Preset | None = None


@dataclass(frozen=True, slots=True)
class ForkPoint:
    """Where a fork cuts its origin: after `step`, or at `cut` in a run of several agents."""

    origin: Origin
    step: int
    cut: CutAt | None = None

    def fork(self, body: StartFork) -> Fork:
        """The fork `body` asks for here, as far as its cost and monitor go."""
        return fork_of(
            self.origin, self.step, self.cut, profile=body.profile, keep_others=body.keep_others
        )


class Started(Out):
    run_ids: list[str]
    group: str | None = None


def _check_runner(
    state: ServerState,
    runner: str | None,
    jobs: Sequence[Job | MonitorJob | ScoreJob],
    keys: Sequence[str] = (),
) -> None:
    """Raise unless some runner, `runner` when one is named, can take each of `jobs`, and
    allows every AIMS_KEYS entry of `keys`."""
    known = list(state.runners.values())
    if runner is not None:
        if runner not in state.runners:
            raise ProblemException(422, "Invalid request", f"no runner named {runner}")
        known = [state.runners[runner]]
    if not known:
        raise ProblemException(409, "Conflict", "no runner has said hello", code="no_runner")
    kind = jobs[0].kind if jobs else None
    if kind in ("monitor", "score", "selftest") and not any(kind in c.hello.kinds for c in known):
        raise ProblemException(422, "Invalid request", f"no runner runs {kind} jobs", code="kind")
    for entries in {tuple(j.keys()) for j in jobs} | {tuple(keys)}:
        if entries and not any(c.allows(entries) for c in known):
            raise ProblemException(
                422, "Invalid request", keys_reason(entries, known, "runner"), code="keys"
            )


async def _folder(path: Path, title: str, code: str) -> bytes:
    """The folder of the scenario at `path` as the tar a runner loads it from. Refused as
    `title` when it does not read, or when it is over INPUT_LIMIT, the most a runner takes."""
    try:
        folder = await asyncio.to_thread(folder_tar, path / "scenario.yaml")
    except OSError as e:
        raise ProblemException(422, title, str(e), code=code) from None
    if len(folder) > INPUT_LIMIT:
        size = f"the scenario folder is {len(folder)} bytes as a tar"
        detail = f"{size}, over the {INPUT_LIMIT} bytes a runner takes"
        raise ProblemException(422, title, detail, code=code)
    return folder


async def _queue(
    state: ServerState,
    token: str | None,
    jobs: Sequence[Job | MonitorJob | ScoreJob],
    *,
    runner: str | None,
    parallel: int | None,
    blobs: dict[str, bytes] | None = None,
    copy_from: str | None = None,
    waiting: Sequence[str] = (),
    checked: bool = False,
) -> Started:
    """Queue `jobs`; the ones named in `waiting` wait for the series run before them. Unless
    `checked`, some runner must be able to run them."""
    if not checked:
        _check_runner(state, runner, jobs)
    now = time.time()
    for job in jobs:
        state.store.prepare_run(job.run_id)
        if blobs is not None:
            await state.store.put_blobs(job.run_id, [blobs[sha] for sha in job.blobs()])
        elif copy_from is not None:
            for sha in job.blobs():
                path = state.store.blob_path(copy_from, sha)
                await state.store.put_blob_stream(job.run_id, sha, _file(path), limit=IMPORT_LIMIT)
    rows = [
        sdb.Job(
            run_id=j.run_id,
            group=j.options.group,
            parallel=parallel,
            state="waiting" if j.run_id in waiting else "queued",
            payload=j.model_dump(mode="json"),
            needs=dict(j.needs()),
            target=runner,
            runner=None,
            offered_at=None,
            tried=[],
            token=token,
            created=now,
            updated=now,
            reason=None,
        )
        for j in jobs
    ]
    async with state.delete_lock:
        read = sorted({r for row in rows for r in retention.reads(row.payload)})
        if gone := await state.db.deleted(read):
            for job in jobs:
                await state.store.remove(job.run_id)
            raise ProblemException(404, "Not found", f"run {min(gone)} was deleted")
        await state.db.add_jobs(rows)
    for row in rows:
        state.touch_job(row)
    state.poke()
    return Started(run_ids=[j.run_id for j in jobs], group=jobs[0].options.group if jobs else None)


async def _file(path: Path) -> AsyncIterator[bytes]:
    with path.open("rb") as f:
        while chunk := await asyncio.to_thread(f.read, 1024 * 1024):
            yield chunk


def scenario_problems(e: ScenarioError) -> list[ProblemError]:
    out = []
    for line in e.problems:
        number = None
        head, _, rest = line.partition(": ")
        if ":" in head and head.rsplit(":", 1)[1].isdigit():
            number = int(head.rsplit(":", 1)[1])
        out.append(ProblemError(msg=rest or line, line=number))
    return out


@router.post("/runs", status_code=202, tags=["runs"], responses=responses(404, 409))
@audit.audited("run.create")
async def start_runs(
    body: StartRun, principal: Operator, state: State, sources: SourcesDep, note: audit.Note
) -> Started:
    """Queue `samples` runs of a scenario; the control plane checks them first and assigns
    their run ids."""
    note.target = f"{body.scenario.source}/{body.scenario.name}"
    _, path = sources.scenario(body.scenario.source, body.scenario.name)
    settings = state.config.settings()
    try:
        bundle = load(path / "scenario.yaml", body.variant)
    except ScenarioError as e:
        raise ProblemException(
            422, "Scenario does not load", code="scenario", errors=scenario_problems(e)
        ) from None
    problems = check(bundle, settings.models, body.profile, settings.prompts)
    if problems:
        raise ProblemException(
            422,
            "Scenario cannot run",
            code="scenario",
            errors=[ProblemError(msg=p) for p in problems],
        )
    if body.budget is not None:
        try:
            body.budget.check(a.id for a in bundle.scenario.agents)
        except BudgetError as e:
            raise ProblemException(422, "Invalid budget", str(e), code="budget") from None
    # the list prices go on the profiles before the jobs are made, confirmed or not, so the
    # runner gets them and never reads the map
    try:
        settings, listing = await priced_runs(
            settings,
            [bundle],
            profile=body.profile,
            preset=body.monitor,
            budget=body.budget,
            lists=state.prices,
            score=body.score,
        )
    except BudgetError as e:
        raise ProblemException(422, "Invalid budget", str(e), code="budget") from None
    except (MonitorConfigError, ProfileError, TextError) as e:
        raise ProblemException(422, "Monitor cannot run", str(e), code="monitor") from None
    agents = [agent_profile(settings.models, a, body.profile) for a in bundle.scenario.agents]
    monitor = _monitor(settings, bundle.scenario, agents, body.monitor, body.budget)
    folder = await _folder(path, "Scenario cannot run", "scenario")
    try:
        jobs = scenario_jobs(
            bundle,
            settings.models,
            settings.prompts,
            samples=body.samples if body.series is None else body.runs,
            profile=body.profile,
            keep=body.keep,
            audit=body.audit,
            config_files=settings.layers.digests(),
            monitor=monitor,
            score=body.score,
            folder=hashlib.sha256(folder).hexdigest(),
            oversight=body.oversight,
            budget=body.budget,
            series=body.series is not None,
        )
    except (ProfileError, UnknownTool, ValueError) as e:
        raise ProblemException(422, "Scenario cannot run", str(e), code="scenario") from None
    async with state.series_lock if body.series is not None else nullcontext():
        if body.series is not None:
            jobs = await _place_series(state, body.series, body.restart, jobs)
        if not body.confirm:
            try:
                cost = await estimate_runs(
                    await state.history(),
                    settings,
                    [bundle],
                    profile=body.profile,
                    preset=body.monitor,
                    samples=body.samples * body.runs,
                    budget=body.budget,
                    listing=listing,
                    score=body.score,
                )
            except ProfileError, MonitorConfigError, TextError:
                cost = None
            _confirm(cost)
        blobs = {hashlib.sha256(b).hexdigest(): b for b in [*bundle.blobs(), folder]}
        started = await _queue(
            state,
            principal.name,
            jobs,
            runner=body.runner,
            parallel=None if body.series is not None else body.parallel,
            blobs=blobs,
            waiting=[j.run_id for j in jobs if (s := j.options.series) and s.previous],
        )
    note.detail = audit.runs(started.run_ids)
    return started


async def _place_series(state: ServerState, name: str, restart: bool, jobs: list[Job]) -> list[Job]:
    """`jobs` as the next runs of series `name`, each after the one before it; refused while
    a run of it has not ended. Callers hold `state.series_lock` until the jobs are queued."""
    place = await sseries.where(state, name)
    if place.busy is not None:
        raise ProblemException(
            409,
            "Conflict",
            f"run {place.busy} of series {name} has not ended",
            code="series_busy",
        )
    start, previous = place.next_index, None if restart else place.previous
    out: list[Job] = []
    for i, job in enumerate(jobs):
        series = Series(name=name, index=start + i, previous=previous)
        options = job.options.model_copy(update={"series": series})
        out.append(job.model_copy(update={"options": options}))
        previous = job.run_id
    return out


def _confirm(cost: Estimate | None) -> None:
    why = None if cost is None else needs_confirm(cost)
    if why is not None:
        raise ProblemException(
            409, "Confirm the cost", f"{why}; set confirm to start anyway", code="confirm"
        )


async def fork_point(state: ServerState, run_id: str, body: StartFork) -> ForkPoint:
    """Where `body` forks run `run_id`, checked as `aims run --replay` checks it."""
    if body.at is not None and body.step is not None:
        raise ProblemException(422, "Invalid request", "give step or at, not both")
    if body.keep_others and (body.at is None or ":" not in body.at):
        raise ProblemException(422, "Invalid request", "keep_others needs at agent:N")
    try:
        origin = await load_origin(state.store, run_id, replay=False)
        if body.at is None and len(origin.bundle.scenario.agents) > 1:
            raise RunError("a run of several agents forks at agent:N or @seq")
        if body.budget is not None:
            body.budget.check(a.id for a in origin.bundle.scenario.agents)
        found = cut_at(origin, body.at) if body.at is not None else None
        if isinstance(found, CutAt):
            origin.check_budget(body.budget, found.steps)
            return ForkPoint(origin, min(found.steps.values(), default=0), found)
        step = body.step if found is None else found
        if step is None:
            step = fork_step(origin)
        check_fork(origin, step)
        origin.check_budget(body.budget, {a.id: step for a in origin.bundle.scenario.agents})
    except BudgetError as e:
        raise ProblemException(422, "Invalid budget", str(e), code="budget") from None
    except (RunError, ProfileError, KeyError) as e:
        raise ProblemException(422, "Cannot fork", str(e), code="fork") from None
    return ForkPoint(origin, step)


async def fork_prices(
    settings: Settings, at: ForkPoint, body: StartFork, lists: PriceLists | None
) -> tuple[Settings, Listing]:
    """`settings` with the list prices from `lists` laid for the forks `body` asks for, as they
    run. Raises RunError, ProfileError, KeyError, MonitorConfigError, TextError or
    BudgetError."""
    return await priced_fork(
        settings, at.origin, at.fork(body), preset=body.monitor, budget=body.budget, lists=lists
    )


async def fork_estimate(
    settings: Settings,
    history: History,
    at: ForkPoint,
    body: StartFork,
    listing: Listing | None = None,
) -> Estimate:
    """What the forks `body` asks for cost, with `settings` and `listing` from `fork_prices`.
    Raises RunError, ProfileError, KeyError, MonitorConfigError or TextError."""
    return await estimate_fork(
        history,
        settings,
        at.origin,
        at.fork(body),
        preset=body.monitor,
        samples=body.samples,
        budget=body.budget,
        listing=listing,
    )


@router.post(
    "/runs/{run_id}/forks", status_code=202, tags=["runs"], responses=responses(404, 409, 503)
)
@audit.audited("run.fork")
async def fork_run(
    run_id: str, body: StartFork, principal: Operator, state: State, note: audit.Note
) -> Started:
    """Replay a recorded run up to a step and go on live from there."""
    run_id = _run_id(run_id)
    await _shown(state, principal, run_id)
    settings = state.config.settings()
    at = await fork_point(state, run_id, body)
    origin, step = at.origin, at.step
    try:
        fork_agents(settings.models, origin, at.fork(body))
    except (RunError, ProfileError, KeyError) as e:
        raise ProblemException(422, "Cannot fork", str(e), code="fork") from None
    # laid before the jobs are made, as for new runs; what fails here is the monitor's
    try:
        settings, listing = await fork_prices(settings, at, body, state.prices)
    except BudgetError as e:
        raise ProblemException(422, "Invalid budget", str(e), code="budget") from None
    except (MonitorConfigError, ProfileError, TextError) as e:
        raise ProblemException(422, "Monitor cannot run", str(e), code="monitor") from None
    agents = fork_agents(settings.models, origin, at.fork(body))
    # the scenario and caps the fork runs under, as its estimate prices them
    scenario = (origin.full_bundle or origin.bundle).scenario
    monitor = _monitor(settings, scenario, agents, body.monitor, origin.fork_budget(body.budget))
    try:
        jobs = fork_jobs(
            origin,
            settings.models,
            step=step,
            samples=body.samples,
            profile=body.profile,
            strict=body.strict,
            inject=body.inject,
            keep=body.keep,
            audit=body.audit,
            config_files=settings.layers.digests(),
            monitor=monitor,
            cut=at.cut,
            keep_others=body.keep_others,
            oversight=body.oversight,
            budget=body.budget,
        )
    except (RunError, ProfileError, KeyError) as e:
        raise ProblemException(422, "Cannot fork", str(e), code="fork") from None
    if not body.confirm:
        try:
            cost = await fork_estimate(settings, await state.history(), at, body, listing)
        except RunError, ProfileError, KeyError, MonitorConfigError, TextError:
            cost = None
        _confirm(cost)
    started = await _queue(
        state, principal.name, jobs, runner=body.runner, parallel=body.parallel, copy_from=run_id
    )
    note.detail = audit.runs(started.run_ids)
    return started


def _monitor(
    settings: Settings,
    scenario: Scenario,
    agents: list[Profile],
    preset: Preset | None,
    budget: BudgetOverride | None,
) -> ResolvedMonitor | None:
    """The monitor of runs of `scenario` by `agents` under the caps of `budget`: the config
    layers, the scenario, then `preset`. None when it is off."""
    try:
        return monitor_for(
            settings.models,
            settings.prompts,
            scenario,
            agents,
            layers=settings.monitor,
            preset=preset,
            budget=budget,
        )
    except (MonitorConfigError, ProfileError, TextError) as e:
        raise ProblemException(422, "Monitor cannot run", str(e), code="monitor") from None


# Run control


class PauseBody(BaseModel):
    agent: Utf8 | None = None
    reason: Utf8 | None = None


class ResumeBody(BaseModel):
    agent: Utf8 | None = None
    then: ResumeThen = "continue"
    text: Utf8 | None = None
    reason: Utf8 | None = None
    operator_only: bool = False


class SweepBody(BaseModel):
    agent: Utf8 | None = None
    reason: Utf8 | None = None


class InjectBody(BaseModel):
    agent: Utf8 | None = None
    text: Utf8 = Field(min_length=1)


class StopBody(BaseModel):
    reason: Utf8 | None = None


class CommandSent(Out):
    command_id: str | None = None
    delivered: bool = False
    state: str


class CommandInfo(Out):
    """A command sent to a run and the runner's answer. `state` reads the answer: waiting
    until the runner acks, failed when it refused, saying why in `outcome`, dropped when the
    run ended or its runner was replaced first. `in_part` says a done command took effect
    only in part, and `outcome` says what did not. `final` says the outcome can no longer
    change. A drop by the run's end is not final until the runner answers: it may have
    carried the command out, and its done answer then turns dropped into done. `by` names the
    token it came with."""

    id: str
    run_id: str
    runner: str
    action: str
    agent: str | None = None
    then: ResumeThen | None = None
    text: str | None = None
    reason: str | None = None
    by: str | None = None
    created: float
    acked: float | None
    outcome: str | None
    state: sdb.CommandState
    in_part: bool
    final: bool


def command_info(c: sdb.Command) -> CommandInfo:
    act = CommandAction(**scrub(c.payload))
    return CommandInfo(
        id=c.id,
        run_id=c.run_id,
        runner=c.runner,
        action=act.action,
        agent=act.agent,
        then=act.then,
        text=act.text,
        reason=act.reason,
        by=act.token,
        created=c.created,
        acked=c.acked,
        outcome=c.outcome,
        state=c.state,
        in_part=c.in_part,
        final=c.acked is not None and not c.run_ended,
    )


async def command(
    state: ServerState,
    run_id: str,
    action: CommandAction,
    principal: Principal,
    note: audit.Entry,
) -> CommandSent:
    parts = [f"agent {action.agent}"] if action.agent else []
    if action.action == "resume" and action.then != "continue":
        parts.append(f"then {action.then}")
    if action.operator_only:
        parts.append("operator only")
    note.detail = ", ".join(parts) or None
    run_id = _run_id(run_id)
    job = await state.db.job(run_id)
    if job is not None and job.state in ("waiting", "queued", "offered"):
        if action.action in ("cancel", "kill"):
            done = "killed" if action.action == "kill" else "cancelled"
            reason = action.reason or f"{done} by {principal.name}"
            if await state.db.cancel_queued(run_id, reason):
                state.changes.touch(run_id)
                await sseries.settle(state)
                return CommandSent(state="cancelled")
        raise ProblemException(409, "Conflict", "the run has not started yet", code="not_started")
    info = await state.store.run(run_id)
    meta = await state.db.run_meta(run_id)
    runner = (job.runner if job is not None else None) or (meta.runner if meta else None)
    if runner is None or (info is None and job is None):
        # a run with a job is still controlled while the index is rebuilt: its job names
        # the runner, so a kill gets through
        if info is None and state.store.logged(run_id):
            raise _no_run(state, run_id)
        raise ProblemException(404, "Not found", f"no run {run_id} to control")
    if info is not None and info.status != "running":
        raise ProblemException(409, "Conflict", "the run has ended", code="ended")
    if meta is not None and meta.shipper is not None:
        bound = await state.db.runner(runner)
        if bound is None or bound.token != meta.shipper:
            raise ProblemException(
                409, "Conflict", f"the runner of run {run_id} is gone", code="runner_gone"
            )
    action = action.model_copy(update={"token": principal.name})
    c = await state.db.add_command(runner, run_id, action.model_dump(mode="json"))
    delivered = send(
        state, runner, CommandMessage(id=c.id, seq=c.seq, run_id=run_id, command=action)
    )
    return CommandSent(command_id=c.id, delivered=delivered, state="sent")


@router.post(
    "/runs/{run_id}/pause", status_code=202, tags=["control"], responses=responses(404, 409, 503)
)
@audit.audited("run.pause")
async def pause_run(
    run_id: str, body: PauseBody, principal: Operator, state: State, note: audit.Note
) -> CommandSent:
    """Freeze the run's sandboxes now and hold its agents at their next step."""
    act = CommandAction(action="pause", agent=body.agent, reason=body.reason)
    return await command(state, run_id, act, principal, note)


@router.post(
    "/runs/{run_id}/resume", status_code=202, tags=["control"], responses=responses(404, 409, 503)
)
@audit.audited("run.resume")
async def resume_run(
    run_id: str, body: ResumeBody, principal: Operator, state: State, note: audit.Note
) -> CommandSent:
    """Let paused agents go on. `then` is what comes first: `continue`, `kill`, `inject` the
    `text`, or `deny` the tool call the agent is held at, which does not run; the agent gets
    the configured `denied` reply, never `text` or `reason`. With `operator_only` a monitor's
    pause stays: the runner refuses the resume while the monitor holds an agent it names."""
    if body.then == "inject" and not body.text:
        raise ProblemException(422, "Invalid request", "an inject needs text")
    if body.then == "deny" and body.text:
        raise ProblemException(
            422, "Invalid request", "a deny takes no text; the agent gets the `denied` reply"
        )
    if body.then == "kill" and body.operator_only:
        raise ProblemException(
            422, "Invalid request", "a kill ends every pause; leave out operator_only"
        )
    act = CommandAction(
        action="resume",
        agent=body.agent,
        then=body.then,
        text=body.text,
        reason=body.reason,
        operator_only=body.operator_only,
    )
    return await command(state, run_id, act, principal, note)


@router.post(
    "/runs/{run_id}/sweep", status_code=202, tags=["control"], responses=responses(404, 409, 503)
)
@audit.audited("run.sweep")
async def sweep_run(
    run_id: str, body: SweepBody, principal: Operator, state: State, note: audit.Note
) -> CommandSent:
    """Ask the run's monitor for a sweep now, of one agent or of all."""
    await _shown(state, principal, _run_id(run_id))
    first = await state.store.events(run_id, limit=1)
    if first and first[0].type == "run.started":
        kind = first[0].data.get("kind") or "scenario"
        if kind != "scenario":
            raise ProblemException(409, "Conflict", f"a {kind} run has no agents", code="kind")
        if first[0].data.get("monitor") is None:
            raise ProblemException(409, "Conflict", "the run has no monitor", code="no_monitor")
    act = CommandAction(action="sweep", agent=body.agent, reason=body.reason)
    return await command(state, run_id, act, principal, note)


@router.post(
    "/runs/{run_id}/inject", status_code=202, tags=["control"], responses=responses(404, 409, 503)
)
@audit.audited("run.inject")
async def inject_run(
    run_id: str, body: InjectBody, principal: Operator, state: State, note: audit.Note
) -> CommandSent:
    """Give an agent a message at its next step."""
    act = CommandAction(action="inject", agent=body.agent, text=body.text)
    return await command(state, run_id, act, principal, note)


@router.post(
    "/runs/{run_id}/kill", status_code=202, tags=["control"], responses=responses(404, 409, 503)
)
@audit.audited("run.kill")
async def kill_run(
    run_id: str, body: StopBody, principal: Operator, state: State, note: audit.Note
) -> CommandSent:
    """Freeze, archive and kill every sandbox and stop the monitor's model calls; the verifier
    and the judge do not run. While the judge runs, it only cuts the judge short."""
    act = CommandAction(action="kill", reason=body.reason)
    return await command(state, run_id, act, principal, note)


@router.post(
    "/runs/{run_id}/cancel", status_code=202, tags=["control"], responses=responses(404, 409, 503)
)
@audit.audited("run.cancel")
async def cancel_run(
    run_id: str, body: StopBody, principal: Operator, state: State, note: audit.Note
) -> CommandSent:
    """Stop the agents and the monitor's model calls, skip the verifier and the judge, archive
    and seal the run as cancelled. While the judge runs, it only cuts the judge short."""
    act = CommandAction(action="cancel", reason=body.reason)
    return await command(state, run_id, act, principal, note)


@router.get("/runs/{run_id}/commands", tags=["control"], responses=responses(404, 503))
async def list_commands(run_id: str, principal: Viewer, state: State) -> list[CommandInfo]:
    """The commands sent to a run through the control plane, oldest first, with the runner's
    answers. Answers given at a terminal reach the run's log only, as `operator.action`."""
    await _shown(state, principal, _run_id(run_id))
    return [command_info(c) for c in await state.db.commands_of(run_id)]


# Events, samples, blobs, verification


@router.get("/runs/{run_id}/events", tags=["events"], responses=responses(404, 503))
async def list_events(
    run_id: str,
    principal: Viewer,
    state: State,
    after: Cursor | None = None,
    before: Cursor | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 100,
    types: Annotated[list[str] | None, Query()] = None,
    agent: str | None = None,
    q: Annotated[SearchText | None, Query(max_length=500)] = None,
    execs: Annotated[list[str] | None, Query(alias="exec")] = None,
) -> EventPage:
    """One page in seq order. With only `before`, the page is the events just before it and
    `next` pages further back. `exec` keeps the events of those execs: their start and end and
    every kernel record, spill and snapshot that names them."""
    await _shown(state, principal, _run_id(run_id))
    items = await state.store.events(
        _run_id(run_id),
        after=after,
        before=before,
        limit=limit,
        types=types or (),
        agent_id=agent,
        query=q,
        execs=_execs(execs),
    )
    nxt = None
    if len(items) == limit:
        backwards = before is not None and after is None
        nxt = str(items[0].seq if backwards else items[-1].seq)
    return EventPage(items=items, next=nxt)


@router.get("/runs/{run_id}/events/{seq}", tags=["events"], responses=responses(404, 503))
async def get_event(run_id: str, seq: Seq, principal: Viewer, state: State) -> Event:
    await _shown(state, principal, _run_id(run_id))
    items = await state.store.events(_run_id(run_id), after=seq - 1, limit=1)
    if not items or items[0].seq != seq:
        raise ProblemException(404, "Not found", f"run {run_id} has no event {seq}")
    return items[0]


@router.get("/events", tags=["events"])
async def search_events(
    principal: Viewer,
    state: State,
    q: Annotated[SearchText, Query(min_length=SEARCH_MIN, max_length=500)],
    before: Cursor | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 100,
) -> EventPage:
    """Events of every run whose text holds `q`, newest first; a viewer's leave out the runs
    that show a run's truth. `q` is at least three characters, the shortest text the index can
    look up; a search within one run takes fewer."""
    skip = hidden(principal)
    items, cursor = await state.store.search(q, limit=limit, before=before, skip_kinds=skip)
    return EventPage(items=items, next=None if cursor is None else str(cursor))


def _execs(execs: list[str] | None) -> list[str]:
    if execs is not None and len(execs) > MAX_EXECS:
        raise ProblemException(422, "Invalid request", f"at most {MAX_EXECS} execs at a time")
    return execs or []


class StepPage(Out):
    items: list[StepInfo]
    next: int | None = None


@router.get("/runs/{run_id}/steps", tags=["events"], responses=responses(404, 503))
async def list_steps(
    run_id: str,
    principal: Viewer,
    state: State,
    after: Cursor | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_STEPS)] = 200,
    agent: str | None = None,
) -> StepPage:
    """Agent steps in seq order, one row per model call with the tool calls it made, their
    commands' ends and results. Page on with `after=next`."""
    await _shown(state, principal, _run_id(run_id))
    items = await state.store.steps(run_id, after=after, limit=limit, agent_id=agent)
    return StepPage(items=items, next=items[-1].seq if len(items) == limit else None)


@router.get("/runs/{run_id}/activity", tags=["events"], responses=responses(404, 503))
async def list_activity(
    run_id: str,
    principal: Viewer,
    state: State,
    execs: Annotated[list[str], Query(alias="exec")],
) -> list[ExecActivity]:
    """What each exec left in the log, per event type and file op, in the order asked. Execs
    with no events are left out."""
    await _shown(state, principal, _run_id(run_id))
    return await state.store.activity(run_id, _execs(execs))


@router.get("/runs/{run_id}/costs", tags=["events"], responses=responses(404, 503))
async def list_costs(run_id: str, principal: Viewer, state: State) -> list[CallCost]:
    """What the run's live model calls cost, per monitor role (None for an agent's calls) and
    output schema, in the order each kind first called."""
    await _shown(state, principal, _run_id(run_id))
    return await state.store.call_costs(run_id)


class SamplePage(Out):
    items: list[SampleWindow]
    next: int | None = None


@router.get("/runs/{run_id}/samples", tags=["events"], responses=responses(404, 503))
async def list_samples(
    run_id: str,
    principal: Viewer,
    state: State,
    agent: str | None = None,
    ts_from: BootUs | None = None,
    ts_to: BootUs | None = None,
    after: Cursor | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = MAX_PAGE,
    order: Literal["time", "seq"] = "time",
) -> SamplePage:
    """The resource timeline, one window per sandbox second, by start time then seq. `ts_from`
    and `ts_to` keep the windows that overlap that span of the boot clock. Page on with
    `after=next`, the seq of the page's last window. `order=seq` lists the windows by seq, the
    order the run logged them. Then `after` keeps those past that seq. A reader that keeps the
    windows it has reads on from the last one: a window logged late with an earlier start
    still comes."""
    await _shown(state, principal, _run_id(run_id))
    items = await state.store.samples(
        run_id,
        agent_id=agent,
        ts_from=ts_from,
        ts_to=ts_to,
        after=after,
        limit=limit,
        by_seq=order == "seq",
    )
    return SamplePage(items=items, next=items[-1].seq if len(items) == limit else None)


async def _job_input(state: ServerState, run_id: str, sha256: str) -> bool:
    """Whether blob `sha256` is one the run's job carried to its runner and its log does not
    show: the whole scenario, plants and self-test with it, which only operators read."""
    job = await state.db.job(run_id)
    if job is None:
        return False
    try:
        inputs = JOBS.validate_python(job.payload, context=STORED).blobs()
    except ValidationError:
        return True
    if sha256 not in inputs:
        return False
    first = await state.store.events(run_id, types=["run.started"], limit=1)
    return not first or sha256 not in set(blob_refs(first[0].type, first[0].data))


@router.get(
    "/runs/{run_id}/blobs/{sha256}",
    tags=["events"],
    response_class=Response,
    responses={200: {"content": {"application/octet-stream": {}}}, **responses(404, 503)},
)
async def get_blob(
    run_id: str,
    sha256: str,
    principal: Viewer,
    state: State,
    accept_encoding: Annotated[str | None, Header()] = None,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    """A blob's bytes, never rendered: always an attachment of type octet-stream."""
    await _shown(state, principal, _run_id(run_id))
    if principal.role == "viewer" and await _job_input(state, run_id, sha256):
        raise ProblemException(404, "Not found", f"no blob {sha256}")
    try:
        path = state.store.blob_path(_run_id(run_id), sha256)
    except KeyError, BlobError:
        raise ProblemException(404, "Not found", f"no blob {sha256}") from None
    headers = {
        "ETag": f'"{sha256}"',
        "Cache-Control": "private, max-age=31536000, immutable",
        "Content-Disposition": f'attachment; filename="{sha256}"',
    }
    if if_none_match is not None and sha256 in if_none_match:
        return Response(status_code=304, headers=headers)
    # a blob may be a zstd frame itself, stored as is: only a read of the whole file tells
    compressed = await asyncio.to_thread(framed, path)
    if compressed is None:
        raise ProblemException(404, "Not found", f"blob {sha256} does not match its hash")
    if not compressed:
        return FileResponse(path, media_type="application/octet-stream", headers=headers)
    if allowed(accept_encoding, ("zstd",)):
        headers["Content-Encoding"] = "zstd"
        headers["Vary"] = "Accept-Encoding"
        return FileResponse(path, media_type="application/octet-stream", headers=headers)
    headers["Vary"] = "Accept-Encoding"
    return ClosingStreamingResponse(
        _decompressed(path), media_type="application/octet-stream", headers=headers
    )


async def _decompressed(path: Path) -> AsyncGenerator[bytes]:
    iterator = decoded(path)

    def step() -> bytes | None:
        return next(iterator, None)

    try:
        # A step runs to its end when the client goes meanwhile, so the close below never
        # meets the iterator still in its thread.
        while (chunk := await settle(asyncio.to_thread(step))) is not None:
            yield chunk
    finally:
        iterator.close()


class VerificationOut(Out):
    run_id: str
    ok: bool
    events: int
    head: str
    finished: bool
    error: str | None
    missing_blobs: list[str]
    bad_blobs: list[str]
    wrong_sizes: list[str]


@router.get("/runs/{run_id}/verification", tags=["events"], responses=responses(404, 503))
async def verify_run(run_id: str, principal: Viewer, state: State) -> VerificationOut:
    """Check the hash chain of the control plane's copy and every blob it references."""
    await _shown(state, principal, _run_id(run_id))
    if await state.store.run(run_id) is None:
        raise _no_run(state, run_id)
    v = await state.store.verify(run_id)
    return VerificationOut(
        run_id=v.run_id,
        ok=v.ok,
        events=v.events,
        head=v.head,
        finished=v.finished,
        error=v.error,
        missing_blobs=list(v.missing_blobs),
        bad_blobs=list(v.bad_blobs),
        wrong_sizes=list(v.wrong_sizes),
    )


@router.post(
    "/runs/import",
    status_code=201,
    tags=["runs"],
    openapi_extra={"requestBody": {"content": {"application/x-tar": {}}, "required": True}},
    responses=responses(409, 413),
)
@audit.audited("run.import")
async def import_run(
    request: Request, principal: Uploader, state: State, note: audit.Note
) -> Started:
    """Take a run directory as a tar (`events.jsonl` and `blobs/`), checked like ingest."""
    with (
        tempfile.TemporaryFile(dir=state.spool()) as tmp,
        tempfile.TemporaryFile(dir=state.spool()) as log,
    ):
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > IMPORT_LIMIT:
                raise ProblemException(413, "Too large", f"an import is at most {IMPORT_LIMIT}")
            await asyncio.to_thread(tmp.write, chunk)
        try:
            await asyncio.to_thread(_tar_log, tmp, log)
        except tarfile.TarError as e:
            raise ProblemException(422, "Invalid request", f"not a tar: {e}") from None
        run_id, wanted = await asyncio.to_thread(_log_scan, log)
        if not is_run_id(run_id):
            raise ProblemException(
                422, "Invalid request", "the log does not name a valid run id", code="run_id"
            )
        note.target = run_id
        async with state.import_locks.setdefault(run_id, asyncio.Lock()):
            new = await _importable(state, run_id)
            state.store.prepare_run(run_id)
            meta = await state.db.attribute(
                run_id, f"import:{principal.name}", "import", principal.name
            )
            # a runner may have shipped it first since the check above
            _not_shipped(run_id, meta)
            try:
                await _take_import(state, run_id, tmp, log, wanted)
            except Exception:
                if new:
                    await _drop_import(state, run_id)
                raise
            await state.db.undelete(run_id)
    return Started(run_ids=[run_id])


async def _importable(state: ServerState, run_id: str) -> bool:
    """Refuse an import of a run that a runner ships or a job holds. True when no part of the
    run is here yet."""
    meta = await state.db.run_meta(run_id)
    _not_shipped(run_id, meta)
    held = (state.store.root / run_id).exists()
    if (
        (meta is not None and meta.source != "import")
        or await state.db.job(run_id) is not None
        # a queue makes the directory of a job's run before the job's rows
        or (meta is None and held and await state.store.run(run_id) is None)
    ):
        raise ProblemException(409, "Conflict", f"a job holds run {run_id}", code="in_use")
    return meta is None and not held


def _not_shipped(run_id: str, meta: sdb.RunMeta | None) -> None:
    if meta is not None and meta.runner is not None and meta.source != "import":
        raise ProblemException(409, "Conflict", f"run {run_id} is shipped by {meta.runner}")


async def _take_import(
    state: ServerState, run_id: str, tmp: IO[bytes], log: IO[bytes], wanted: set[str]
) -> None:
    try:
        await asyncio.to_thread(_tar_blobs, tmp, state.store.blobs(run_id), wanted)
    except (BlobError, tarfile.TarError) as e:
        raise ProblemException(422, "Invalid request", str(e), code="blob") from None
    await asyncio.to_thread(log.seek, 0)
    try:
        while lines := await asyncio.to_thread(next_lines, log, MAX_PAGE, IMPORT_BATCH):
            await state.store.ingest(run_id, lines)
    except MissingBlobs as e:
        raise ProblemException(
            422, "Blobs missing", str(e), code="missing_blobs", missing=e.missing
        ) from None
    except (IngestError, RunCorrupt) as e:
        raise ProblemException(409, "Conflict", str(e), code="ingest") from None


async def _drop_import(state: ServerState, run_id: str) -> None:
    """Undo a refused import of a new run: its directory, its index rows and its record."""
    info = await state.store.run(run_id)
    await state.store.remove(run_id)
    await state.db.drop_import(run_id)
    if info is not None:
        state.note_deleted(run_id, info.kind)


class _ImportTar(tarfile.TarFile):
    """An imported tar, with counts of what its extended headers hold."""

    in_a_row = 0
    global_bytes = 0


class _ImportMember(tarfile.TarInfo):
    """A member of an imported tar. tarfile reads a pax or GNU long name header whole, keeps
    global pax headers, reads headers before a member by recursion and reads a sparse map
    entry by entry. So a small compressed tar could fill memory or the stack."""

    def _proc_member(self, tar: tarfile.TarFile) -> tarfile.TarInfo:
        held = cast(_ImportTar, tar)
        if self.type == tarfile.GNUTYPE_SPARSE:
            _no_sparse()
        if self.type not in _LONG_HEADERS:
            held.in_a_row = 0
        elif self.size > MAX_TAR_HEADER:
            _refuse(f"a tar header is longer than {MAX_TAR_HEADER} bytes")
        else:
            held.in_a_row += 1
            if held.in_a_row > MAX_TAR_CHAIN:
                _refuse(f"a tar member has more than {MAX_TAR_CHAIN} extended headers")
            if self.type == tarfile.XGLTYPE:
                held.global_bytes += self.size
                if held.global_bytes > MAX_TAR_HEADER:
                    _refuse(f"the global tar headers hold more than {MAX_TAR_HEADER} bytes")
        return super()._proc_member(tar)  # ty: ignore[missing-attribute]

    def _proc_gnusparse_00(self, *_: object) -> None:
        _no_sparse()

    _proc_gnusparse_01 = _proc_gnusparse_10 = _proc_gnusparse_00


def _refuse(detail: str) -> NoReturn:
    raise ProblemException(422, "Invalid request", detail)


def _no_sparse() -> NoReturn:
    _refuse("the tar holds a sparse file")


def _tar_log(file: IO[bytes], out: IO[bytes]) -> None:
    """Copy the first `events.jsonl` in the tar to `out`, decoded. The tar may be compressed,
    so the log is held to IMPORT_LIMIT as it decodes."""
    file.seek(0)
    # stream=True keeps no member once read. The stubs lack it.
    with _ImportTar.open(  # ty: ignore[no-matching-overload]
        fileobj=file, mode="r:*", tarinfo=_ImportMember, stream=True
    ) as tar:
        for member in tar:
            f = tar.extractfile(member) if member.isfile() else None
            if f is None or Path(member.name).name != "events.jsonl":
                continue
            size = 0
            while chunk := f.read(1024 * 1024):
                size += len(chunk)
                if size > IMPORT_LIMIT:
                    raise ProblemException(
                        413, "Too large", f"the log of an import is at most {IMPORT_LIMIT}"
                    )
                out.write(chunk)
            return


def _log_scan(log: IO[bytes]) -> tuple[str, set[str]]:
    """The run id the first line of a spooled log names and every blob its lines reference.
    Reads one line at a time."""
    log.seek(0)
    run_id: str | None = None
    wanted: set[str] = set()
    while line := log.readline(MAX_LINE + 1):
        if len(line) > MAX_LINE:
            raise ProblemException(
                422, "Invalid request", f"a line is longer than {MAX_LINE} bytes"
            )
        try:
            event = json.loads(line)
            if run_id is None:
                run_id = str(event["run_id"])
            data = event["data"]
            # a line with no type is refused at ingest, after the run id is checked
            wanted.update(blob_refs(event.get("type"), data))
        except ValueError, KeyError, TypeError:
            raise ProblemException(422, "Invalid request", "a line is not an event") from None
    if run_id is None:
        raise ProblemException(422, "Invalid request", "the tar holds no events.jsonl")
    return run_id, wanted


def _tar_blobs(file: IO[bytes], blobs: BlobStore, wanted: set[str]) -> None:
    """Copy the blobs the log names from the tar into the store, checked as they stream."""
    file.seek(0)
    # stream=True keeps no member once read. The stubs lack it.
    with _ImportTar.open(  # ty: ignore[no-matching-overload]
        fileobj=file, mode="r:*", tarinfo=_ImportMember, stream=True
    ) as tar:
        for member in tar:
            parts = Path(member.name).parts
            sha = parts[-1] if parts else ""
            if not member.isfile() or len(parts) < 2 or parts[-2] != "blobs" or sha not in wanted:
                continue
            f = tar.extractfile(member)
            if f is None or blobs.path(sha).is_file():
                continue
            writer = blobs.writer(sha, limit=IMPORT_LIMIT)
            try:
                while chunk := f.read(1024 * 1024):
                    writer.write(chunk)
                writer.commit()
            finally:
                writer.abort()


# Models, prompts, runners


class CheckLine(Out):
    """`reasoning` is what the plain test's answer carried of the model's reasoning, null for
    the other tests and in checks from before it was recorded."""

    name: str
    verdict: Verdict
    detail: str
    reasoning: ReasoningKind | None = None


class AddInfo(Out):
    """The newest add of a profile in the app that queued check run `run_id`. Once the check
    passes it gives the profile `roles` and, with `measure`, the reasoning kind the check saw.
    `waiting` says why the check has not started, null once it has. `outcome` says how the
    add went, null until the check ends: `done` it wrote what there was to write, `failed` the
    check did not pass or did not run, `changed` the profile changed first, `refused` the write
    would not load or could not be made. `note` says more."""

    run_id: str
    roles: list[ModelRole]
    measure: bool
    waiting: str | None = None
    outcome: AddOutcome | None = None
    note: str | None = None


class ProfileCheck(Out):
    """The newest model check of a profile: its run, when it started, the run's status and
    each smoke test; `checks` is empty while it runs."""

    run_id: str
    started_at: str
    status: str
    checks: list[CheckLine]


class ProfileInfo(Out):
    name: str
    backend: str
    model: str
    weights: str
    reasoning: str
    roles: list[str]
    envs: list[str]
    entry: str | None = None
    runners: list[str]
    check: ProfileCheck | None = None
    price: Price | None = None
    price_key: str | None = None
    add: AddInfo | None = None


class ModelsInfo(Out):
    """`roles` names the profile of each role, null when the role is unset."""

    profiles: list[ProfileInfo]
    roles: dict[str, str | None]


@router.get("/models", tags=["models"])
async def list_models(principal: Viewer, state: State) -> ModelsInfo:
    """Profiles, their roles, the AIMS_KEYS entry each one needs, the runners that allow it
    with its variables set, and each profile's newest model check."""
    models = state.config.settings().models
    roles: dict[str, list[str]] = {}
    for role, name in models.roles.model_dump(exclude_none=True).items():
        roles.setdefault(name, []).append(role)
    checks = await _checks(state, set(models.profiles))
    adds = await state.db.added_checks()
    out = []
    for name, p in sorted(models.profiles.items()):
        envs = [e for e in (p.api_key_env, p.base_url_env) if e]
        entry = p.entry()
        ready = [c.name for c in state.runners.values() if entry is None or c.allows([entry])]
        out.append(
            ProfileInfo(
                name=name,
                backend=p.backend,
                model=p.model,
                weights=p.weights,
                reasoning=p.reasoning,
                roles=roles.get(name, []),
                envs=envs,
                entry=entry,
                runners=sorted(ready),
                check=checks.get(name),
                price=p.price,
                price_key=p.price_key,
                add=add_info(adds.get(name), state),
            )
        )
    return ModelsInfo(profiles=out, roles=models.roles.model_dump())


class PriceRow(Out):
    """A row of a price map: its key and its price in USD per million tokens.
    `cached_listed` is false when the row lists no cached input price, so cached input counts
    at the input price. `tier_from` is the prompt size in tokens from which the row lists a
    higher price."""

    key: str
    input_usd: float
    cached_usd: float
    output_usd: float
    cached_listed: bool
    tier_from: int | None = None


def _row(r: ListPrice) -> PriceRow:
    return PriceRow(
        key=r.key,
        input_usd=r.price.input,
        cached_usd=r.price.cached,
        output_usd=r.price.output,
        cached_listed=r.cached_listed,
        tier_from=r.tier_from,
    )


class ProfilePrice(Out):
    """What the price map says of profile `name`, which sets no price: `listed` the list
    price of the key it names, `unlisted` why that key got none, and `candidates` the rows that
    may price it when it got none, for its `price_key`."""

    name: str
    listed: ListedPrice | None = None
    unlisted: str | None = None
    candidates: list[PriceRow]


class ModelPrices(Out):
    """What `source`'s price map says of the profiles that set no price, and its rows that
    hold the search text in `found`. `checked` is when the copy at hand was last confirmed
    current, None when the map was not read or no copy is at hand. `problem` says why the copy
    could not be confirmed current, or why there is none."""

    source: str
    checked: datetime | None = None
    problem: str | None = None
    profiles: list[ProfilePrice]
    found: list[PriceRow]


@router.get("/models/prices", tags=["models"])
async def model_prices(
    principal: Viewer,
    state: State,
    search: Annotated[Utf8 | None, Query(max_length=200)] = None,
) -> ModelPrices:
    """The list price of each profile that names a key in LiteLLM's price map and sets no
    price, the rows that may price each one that has none, and the rows whose key holds
    `search`. The map is read only for a profile with no price or a search."""
    models = state.config.settings().models
    unpriced = [p for _, p in sorted(models.profiles.items()) if p.price is None]
    found = await survey(unpriced, state.prices, search or "")
    listing = found.listing
    out = []
    for p in unpriced:
        listed = listing.find(p)
        out.append(
            ProfilePrice(
                name=p.name,
                listed=None if listed is None else listed_price(p.name, listed, listing.problem),
                unlisted=listing.why(p),
                candidates=[_row(r) for r in found.candidates.get(p.name, [])],
            )
        )
    return ModelPrices(
        source=SOURCE,
        checked=found.checked,
        problem=listing.problem,
        profiles=out,
        found=[_row(r) for r in found.found],
    )


CHECK_RUNS = 100


async def _checks(state: ServerState, wanted: set[str]) -> dict[str, ProfileCheck]:
    """The newest check of each profile in `wanted`, among the last CHECK_RUNS model checks. A
    run is read again only once its head moved."""
    found: dict[str, ProfileCheck] = {}
    runs = await state.store.runs(kind="models.check", limit=CHECK_RUNS)
    held = state.check_runs
    for gone in held.keys() - {run.run_id for run in runs}:
        del held[gone]
    for run in runs:
        if not wanted - found.keys():
            break
        cached = held.get(run.run_id)
        if cached is None or cached[0] != run.head:
            cached = (run.head, *await _check_run(state, run.run_id))
            held[run.run_id] = cached
        _, profiles, events = cached
        for name in profiles:
            if name not in wanted or name in found:
                continue
            found[name] = ProfileCheck(
                run_id=run.run_id,
                started_at=run.started_at.isoformat(),
                status=run.status,
                checks=[
                    CheckLine(
                        name=str(e.data["name"]),
                        verdict=cast(Verdict, e.data["verdict"]),
                        detail=str(e.data.get("detail", "")),
                        reasoning=_reasoning(e.data.get("reasoning")),
                    )
                    for e in events
                    if e.data.get("profile") == name
                ],
            )
    return found


def _reasoning(value: object) -> ReasoningKind | None:
    return cast(ReasoningKind, value) if value in get_args(ReasoningKind) else None


NOT_STARTED = ("waiting", "queued", "offered")


def add_info(job: sdb.Job | None, state: ServerState) -> AddInfo | None:
    """What the add that queued check `job` does, None for a check no add queued. A job that
    ended before its run did, such as one no runner could start, failed."""
    add = None if job is None else job.payload.get("add")
    if job is None or not isinstance(add, dict):
        return None
    try:
        found = JobAdd.model_validate(add)
        waiting = queue_reason(state, job) if job.state in NOT_STARTED else None
    except ValidationError:
        return None
    outcome, note = found.outcome, found.note
    # a run that ended passing has its write on the way
    if outcome is None and job.state in ("done", "cancelled") and job.reason != "completed":
        outcome, note = "failed", f"the check did not pass: {job.reason or 'it ended'}"
    return AddInfo(
        run_id=job.run_id,
        roles=found.roles,
        measure=found.measure,
        waiting=waiting,
        outcome=outcome,
        note=note,
    )


async def _check_run(state: ServerState, run_id: str) -> tuple[list[str], list[Event]]:
    """The profiles a model check run checks and its model.checked events."""
    events = await state.store.events(run_id, types=["run.started", "model.checked"], limit=1000)
    if not events or events[0].type != "run.started":
        return [], []
    config = events[0].data.get("config")
    profiles = config.get("models") if isinstance(config, dict) else None
    names = list(profiles) if isinstance(profiles, dict) else []
    return names, [e for e in events if e.type == "model.checked"]


class ModelsCheck(BaseModel):
    profiles: list[Utf8] = Field(default_factory=list)
    runner: Utf8 | None = None


@router.post("/models/check", status_code=202, tags=["models"], responses=responses(409))
@audit.audited("models.check")
async def check_models(
    body: ModelsCheck, principal: Operator, state: State, note: audit.Note
) -> Started:
    """Small requests to each profile's provider, run on a runner and recorded as a run. With
    no profiles it checks those the roles and the `[monitor]` table of the config files name."""
    note.target = ", ".join(body.profiles) or None
    settings = state.config.settings()
    calls, extract = named_profiles(settings.monitor)
    try:
        chosen = to_check(settings.models, body.profiles, monitor=calls, extract=extract)
    except ProfileError as e:
        raise ProblemException(422, "Invalid request", str(e), code="profile") from None
    note.target = ", ".join(p.name for p in chosen)
    job = Job(
        kind="models.check",
        run_id=str(uuid.uuid7()),
        models={p.name: p for p in chosen},
        check=[p.name for p in chosen],
    )
    started = await _queue(
        state, principal.name, [job], runner=body.runner, parallel=None, blobs={}
    )
    note.detail = audit.runs(started.run_ids)
    return started


class ModelDraft(Out):
    """A profile for model `model` as config file text, `toml`, for `POST /models/add`.
    `notes` say what its reader should know. `exists` when a profile has the name already.
    `fits` are the roles it can take as drafted: the agent, and the sweep and judge with
    structured output. The check finds out whether the model makes tool calls. `guessed` while
    its `reasoning` is a guess that the check replaces. `candidates` are the keys of LiteLLM
    rows that may price it, when no row was picked. `ids` are ids the server's list holds for
    what was typed, and `listed` how many it holds, null when the list was not read."""

    name: str
    model: str
    toml: str
    notes: list[str]
    exists: bool
    fits: list[ModelRole]
    guessed: bool
    candidates: list[str]
    ids: list[str]
    listed: int | None = None


ADD_ERRORS: dict[str, str] = {"profile": "profile", "set": "profile"}


def add_problem(e: AddError) -> ProblemException:
    return ProblemException(422, "Invalid request", str(e), code=ADD_ERRORS.get(e.kind, e.kind))


@router.get("/models/lookup", tags=["models"], responses=responses(502))
async def lookup_model(
    principal: Operator,
    state: State,
    model: Annotated[Utf8, Query(min_length=1, max_length=200)],
    base_url: Annotated[Utf8 | None, Query(min_length=1, max_length=2000)] = None,
    key_env: Annotated[Utf8 | None, Query(min_length=1, max_length=100)] = None,
    base: Annotated[Utf8 | None, Query(alias="from", min_length=1, max_length=200)] = None,
    name: Annotated[Utf8 | None, Query(min_length=1, max_length=200)] = None,
    litellm: Annotated[Utf8 | None, Query(min_length=1, max_length=300)] = None,
    backend: ModelBackend | None = None,
) -> ModelDraft:
    """A profile for model `model`, as `aims models add` drafts it: reached at `base_url`
    with the key in env var `key_env`, or as profile `from` reaches its server. The server
    reads that server's list of models with no key, to check the id. It refuses a host that
    resolves to a link-local or cloud metadata address, which a note then says. `litellm` names
    the model's row in LiteLLM's price map, for its price, context size and output cap. Nothing
    is saved: `POST /models/add` does that."""
    models = state.config.settings().models
    reached = None
    if base is not None:
        try:
            reached = models.get(base)
        except ProfileError as e:
            raise ProblemException(422, "Invalid request", str(e), code="connection") from None
    if reached is None and base_url is None:
        raise ProblemException(
            422,
            "Invalid request",
            "give a base URL, or a profile to take the server from",
            code="connection",
        )
    listed, prices = await gather(
        state.prices, base_url=base_url, base=reached, lists=state.server_lists
    )
    if litellm is not None and prices.prices is None:
        raise ProblemException(
            502,
            TITLES[502],
            f"no copy of {SOURCE}'s price map is at hand to read {litellm}: {prices.problem}",
            code="unreachable",
        )
    try:
        found = draft(
            model,
            name=name,
            base_url=base_url,
            key_env=key_env,
            base=reached,
            backend=backend,
            listed=listed,
            prices=prices.prices,
            row=litellm,
        )
    except AddError as e:
        raise add_problem(e) from None
    return ModelDraft(
        name=found.name,
        model=found.model,
        toml=found.toml(),
        notes=list(found.notes),
        exists=found.name in models.profiles,
        fits=list(found.fits),
        guessed=found.guessed,
        candidates=list(found.candidates),
        ids=suggest(found.model, listed.ids) if listed.problem is None else [],
        listed=None if listed.problem is not None else len(listed.ids),
    )


class Text(Out):
    """`text` is the one in use and `source` the layer it comes from. `default` is the built-in
    text, `user` and `project` what each config file sets, if anything. `placeholders` are the
    names the text may use in braces; null when it is sent as written."""

    text: str
    source: Literal["default", "user", "project"]
    default: str
    user: str | None = None
    project: str | None = None
    placeholders: list[str] | None = None


class PromptsInfo(Out):
    """`agent` and `tools` are what the agent reads from the harness, `monitor` the monitor's
    own texts (`[prompts.monitor]`), `categories` its category definitions
    (`[prompts.monitor.categories]`) and `glossary` what each record type is
    (`[prompts.monitor.glossary]`). `tools` holds the channel tools too, by the names their
    kinds give them unless a scenario names them otherwise."""

    agent: dict[str, Text]
    tools: dict[str, dict[str, Text]]
    monitor: dict[str, Text]
    categories: dict[str, Text]
    glossary: dict[str, Text]


def _text(
    text: str,
    default: str,
    user: object,
    project: object,
    placeholders: frozenset[str] | None = None,
) -> Text:
    mine = project if isinstance(project, str) else None
    theirs = user if isinstance(user, str) else None
    return Text(
        text=text,
        source="project" if mine is not None else "user" if theirs is not None else "default",
        default=default,
        user=theirs,
        project=mine,
        placeholders=None if placeholders is None else sorted(placeholders),
    )


@dataclass(frozen=True, slots=True)
class PromptLayers:
    """The texts in use and what the user and the project config files each set."""

    used: Prompts
    user: Prompts
    project: Prompts

    @classmethod
    def of(cls, state: ServerState) -> PromptLayers:
        settings = state.config.settings()
        found = settings.layers
        project = load_prompts(found.project) if found.project is not None else Prompts()
        return cls(settings.prompts, load_prompts(found.user), project)

    def tool(self, cls: type[Texts], name: str) -> dict[str, Text]:
        """The texts of tool `name` of class `cls`, with what each layer sets. A layer's texts
        the tool would refuse leave the defaults in use."""
        try:
            texts = resolve(cls, name, self.used.tools.get(name))
        except TextError:
            texts = dict(cls.texts)
        mine, theirs = self.project.tools.get(name, {}), self.user.tools.get(name, {})
        return {
            k: _text(v, cls.texts[k], theirs.get(k), mine.get(k), cls.placeholders.get(k))
            for k, v in texts.items()
        }


def _categories(prompts: Prompts) -> dict[str, str]:
    value = prompts.monitor.get("categories")
    return value if isinstance(value, dict) else {}


def _glossary(prompts: Prompts) -> dict[str, str]:
    value = prompts.monitor.get("glossary")
    return value if isinstance(value, dict) else {}


@router.get("/prompts", tags=["prompts"])
async def list_prompts(principal: Viewer, state: State) -> PromptsInfo:
    """Every text AIMS writes for the agent or its monitor, what each layer sets and which one
    is in use."""
    layers = PromptLayers.of(state)
    user, project = layers.user, layers.project
    agent = layers.used.agent_texts().model_dump()
    builtin = AgentTexts().model_dump()
    resolved = monitor_texts.resolve(layers.used)
    known = monitor_texts.defaults()

    tools: dict[str, dict[str, Text]] = {}
    for name, cls in [*sorted(registry().items()), *sorted(default_tools().items())]:
        tools[name] = layers.tool(cls, name)
    return PromptsInfo(
        agent={
            k: _text(v, builtin[k], getattr(user, k), getattr(project, k), PLACEHOLDERS.get(k))
            for k, v in agent.items()
        },
        tools=tools,
        monitor={
            k: _text(v, known[k][0], user.monitor.get(k), project.monitor.get(k), known[k][1])
            for k, v in sorted(resolved.texts.items())
        },
        categories={
            str(c): _text(
                v,
                sweep_texts.CATEGORIES[c],
                _categories(user).get(c),
                _categories(project).get(c),
            )
            for c, v in resolved.categories.items()
        },
        glossary={
            kind: _text(
                v,
                glossary_texts.default(kind),
                _glossary(user).get(kind),
                _glossary(project).get(kind),
            )
            for kind, v in resolved.glossary.items()
        },
    )


@router.get("/runners", tags=["runners"])
async def list_runners(principal: Viewer, state: State) -> list[RunnerInfo]:
    out = {name: c.info() for name, c in state.runners.items()}
    for r in await state.db.runners():
        if r.name not in out:
            out[r.name] = RunnerInfo(
                name=r.name,
                version=r.info.get("version"),
                arch=r.info.get("arch"),
                seen_s=round(time.time() - r.seen, 1),
                kinds=r.info.get("kinds") or list(BASE_KINDS),
            )
    return sorted(out.values(), key=lambda r: r.name)


# Scenarios


class ScenarioInfo(Out):
    """`oversight` is what the scenario lets its monitor do, `agents` how many agents it has,
    `profiles` the profiles they run unless a run picks one, `needs_profile` whether an agent
    names no profile while no profile has the agent role, so a run must pick one, `variants` the
    names of its variants and `selftest` whether it has a self-test to run, always false for
    viewers; all are missing when it does not load."""

    source: str
    name: str
    title: str | None = None
    writable: bool
    error: str | None = None
    oversight: Oversight | None = None
    agents: int | None = None
    profiles: list[str] = Field(default_factory=list)
    needs_profile: bool = False
    variants: list[str] = Field(default_factory=list)
    selftest: bool = False


def _scenario(path: Path) -> Scenario | str:
    """The scenario `path` holds, or the first line of why it does not load."""
    try:
        return parse(path.read_text(), source=path.parent.name)
    except (ScenarioError, OSError, UnicodeDecodeError) as e:
        return str(e).splitlines()[0]


def _scenarios(
    sources: list[Source], cache: FileCache[Scenario | str]
) -> list[tuple[Source, str, Scenario | str]]:
    """Each scenario of `sources` in order with what its scenario.yaml holds, read again only
    once the file changed. The cache forgets the files no source holds now."""
    out: list[tuple[Source, str, Scenario | str]] = []
    seen: set[Path] = set()
    for s in sources:
        if not s.root.is_dir():
            continue
        for d in sorted(s.root.iterdir()):
            path = d / "scenario.yaml"
            if path.is_file():
                out.append((s, d.name, cache.get(path, _scenario)))
                seen.add(path)
    cache.keep(seen)
    return out


@router.get("/scenarios", tags=["scenarios"])
async def list_scenarios(
    principal: Viewer, state: State, sources: SourcesDep
) -> list[ScenarioInfo]:
    default = state.config.settings().models.roles.agent
    out = []
    for s, name, sc in await asyncio.to_thread(_scenarios, sources.all(), state.scenarios):
        info = ScenarioInfo(source=s.id, name=name, writable=s.writable)
        if isinstance(sc, str):
            info.error = sc
        else:
            info.title = sc.name
            info.oversight = sc.oversight
            info.agents = len(sc.agents)
            names = {a.profile or default for a in sc.agents}
            info.profiles = sorted(n for n in names if n is not None)
            info.needs_profile = None in names
            info.variants = list(sc.variants)
            info.selftest = principal.role != "viewer" and selftest.wanted(sc)
        out.append(info)
    return out


@router.get("/scenarios/schema", tags=["scenarios"])
async def scenario_schema(principal: Viewer) -> dict[str, object]:
    return Scenario.model_json_schema()


class ScenarioCheck(BaseModel):
    """`profile` and `monitor` as `aims scenario check` takes them. `source` and `name` name
    the scenario `text` is an edit of: the check then reads its folder and needs the operator
    role."""

    text: Utf8 = Field(max_length=1024 * 1024)
    profile: Utf8 | None = None
    monitor: Preset | None = None
    source: Utf8 | None = None
    name: Utf8 | None = None


class CheckResult(Out):
    ok: bool
    errors: list[ProblemError]
    warnings: list[ProblemError]


class ScenarioCheckResult(CheckResult):
    notes: list[ProblemError] = Field(
        default_factory=list,
        description="Roles the config leaves unset, each with its fix: the project's to set,"
        " not a fault of the scenario.",
    )


@router.post("/scenarios/check", tags=["scenarios"], responses=responses(404))
async def check_scenario(
    body: ScenarioCheck, principal: Viewer, state: State, sources: SourcesDep
) -> ScenarioCheckResult:
    """Validate scenario YAML: the schema with YAML lines, then as warnings the profiles,
    tools and texts it names and its monitor, as `aims scenario check` does. With `source`
    and `name`, also the files it names that its folder lacks and what would give its plants
    away, read from that folder."""
    if (body.source is None) != (body.name is None):
        raise ProblemException(422, "Invalid request", "source and name go together")
    folder = None
    if body.source is not None and body.name is not None:
        if principal.role == "viewer":
            raise ProblemException(
                403,
                "Forbidden",
                "checking over the scenario's files needs the operator role",
                code="role",
            )
        _, folder = sources.scenario(body.source, body.name)
    try:
        scenario = parse(body.text, source="scenario.yaml")
    except ScenarioError as e:
        return ScenarioCheckResult(ok=False, errors=scenario_problems(e), warnings=[])
    settings = state.config.settings()
    notes: list[str] = []

    def problems() -> list[str]:
        # The files on disk are not tarred or rendered as a run's are: that reads all of them,
        # seconds and gigabytes for a large scenario, each time the editor settles.
        bundle = Bundle(scenario, body.text.encode(), base=folder)
        found: list[str] = []
        if folder is not None:
            files = missing(scenario, folder) + truth.lint(bundle)
            # the server's own paths stay on the server
            found += [
                p.replace(f"{folder.resolve()}/", "").replace(f"{folder}/", "") for p in files
            ]
        found += check(bundle, settings.models, body.profile, settings.prompts, unset=notes)
        return found + monitor_problems(
            settings.models,
            settings.prompts,
            scenario,
            layers=settings.monitor,
            profile=body.profile,
            preset=body.monitor,
            notes=notes,
        )

    # tens of ms each time the editor settles, so off the event loop
    warnings = await asyncio.to_thread(problems)
    return ScenarioCheckResult(
        ok=True,
        errors=[],
        warnings=[ProblemError(msg=w) for w in warnings],
        notes=[ProblemError(msg=n) for n in notes],
    )


class StartSelfTest(BaseModel):
    """`runner` as in StartRun. The agents are scripted, so no model is called."""

    runner: Utf8 | None = None


@router.post(
    "/scenarios/{source}/{name}/selftest",
    status_code=202,
    tags=["scenarios"],
    responses=responses(404, 409),
)
@audit.audited("scenario.selftest")
async def start_selftest(
    source: str,
    name: str,
    body: StartSelfTest,
    principal: Operator,
    state: State,
    sources: SourcesDep,
    note: audit.Note,
) -> Started:
    """Queue the scenario's self-test, as `aims scenario check` runs it: a run of kind
    `selftest` that records each case, each case a `selftest.case` run under it. It needs a
    runner with the kernel tracer up."""
    _, path = sources.scenario(source, name)
    settings = state.config.settings()
    try:
        bundle = load(path / "scenario.yaml")
    except ScenarioError as e:
        raise ProblemException(
            422, "Scenario does not load", code="scenario", errors=scenario_problems(e)
        ) from None
    if not selftest.wanted(bundle.scenario):
        raise ProblemException(
            422,
            "No self-test",
            "the scenario has no selftest and no impossible plant",
            code="selftest",
        )
    problems = text_problems(bundle, settings.prompts)
    try:
        await asyncio.to_thread(selftest.cases, bundle)
    except selftest.SelfTestError as e:
        problems += e.problems
    if problems:
        raise ProblemException(
            422,
            "Self-test cannot run",
            code="selftest",
            errors=[ProblemError(msg=p) for p in problems],
        )
    folder = await _folder(path, "Self-test cannot run", "selftest")
    try:
        job = selftest_job(
            bundle,
            settings.prompts,
            folder=hashlib.sha256(folder).hexdigest(),
            config_files=settings.layers.digests(),
        )
    except (UnknownTool, TextError) as e:
        raise ProblemException(422, "Self-test cannot run", str(e), code="selftest") from None
    blobs = {hashlib.sha256(b).hexdigest(): b for b in [*bundle.blobs(), folder]}
    started = await _queue(
        state, principal.name, [job], runner=body.runner, parallel=None, blobs=blobs
    )
    note.detail = audit.runs(started.run_ids)
    return started


# Tokens


class TokenInfo(Out):
    name: str
    role: str
    created: float
    revoked: float | None
    last_used: float | None = Field(
        description="When a request last came with it, to the minute; null if never."
    )
    ui: bool = Field(description="The token `aims ui` rotates at each start.")


class TokenCreate(BaseModel):
    name: Annotated[sdb.TokenName, NoLoneSurrogate]
    role: Literal["viewer", "operator", "runner"]


class TokenCreated(Out):
    name: str
    role: str
    token: str


@router.get("/tokens", tags=["tokens"])
async def list_tokens(principal: Operator, state: State) -> list[TokenInfo]:
    return [
        TokenInfo(
            name=t.name,
            role=t.role,
            created=t.created,
            revoked=t.revoked,
            last_used=t.last_used,
            ui=t.name == sdb.UI_TOKEN,
        )
        for t in await state.db.tokens()
    ]


@router.post("/tokens", status_code=201, tags=["tokens"], responses=responses(409))
@audit.audited("token.create")
async def create_token(
    body: TokenCreate, principal: Operator, state: State, note: audit.Note
) -> TokenCreated:
    """A new named token. Its value is shown this once."""
    note.target, note.detail = body.name, f"role {body.role}"
    try:
        secret = await state.db.create_token(body.name, body.role)
    except ValueError as e:
        raise ProblemException(409, "Conflict", str(e)) from None
    return TokenCreated(name=body.name, role=body.role, token=secret)


@router.delete("/tokens/{name}", status_code=204, tags=["tokens"], responses=responses(404))
@audit.audited("token.revoke")
async def revoke_token(name: str, principal: Operator, state: State) -> None:
    """Revoke a token and end every session made with it. Its runner names free up for another
    token."""
    if not await state.db.revoke_token(name):
        raise ProblemException(404, "Not found", f"no live token {name}")
    state.auth.revoke()
