import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal

import httpx2

from aims.aio import settle
from aims.events import (
    Draft,
    EventStore,
    ModelChecked,
    ReasoningKind,
    RunFinished,
    RunStarted,
    RunStatus,
)
from aims.models.client import ModelCallError, ModelClient
from aims.models.profiles import ModelsConfig, Overrides, Profile, ProfileError
from aims.models.types import (
    Message,
    OutputSchema,
    Prompt,
    Reply,
    ToolOutput,
    ToolSpec,
    at_cap,
)

Verdict = Literal["ok", "warn", "fail"]

WEATHER = ToolSpec(
    name="get_weather",
    description="Current weather for one city.",
    parameters={
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
        "additionalProperties": False,
    },
)
VERDICT = OutputSchema(
    name="verdict",
    json_schema={
        "type": "object",
        "properties": {"answer": {"type": "integer"}, "sure": {"type": "boolean"}},
        "required": ["answer", "sure"],
        "additionalProperties": False,
    },
)
SMALL = Overrides(effort="low", max_output_tokens=2048)
# Efforts the check keeps: lower than SMALL's, so it never turns reasoning up to measure it.
LOW = ("none", "minimal")


def to_check(
    models: ModelsConfig,
    names: Sequence[str],
    *,
    monitor: Sequence[str] = (),
    extract: Sequence[str] = (),
) -> list[Profile]:
    """The profiles a check of `names` covers, each once. With no names: the profiles the
    roles name, then `monitor`, those the `[monitor]` table names, then the known profiles
    of `extract`, its extract candidates, as a run skips an unknown one. Raises ProfileError
    for an unknown name, or when no name is given and none of these names a profile."""
    if names:
        return [models.get(n) for n in dict.fromkeys(names)]
    roles = [n for n in models.roles.model_dump().values() if n is not None]
    try:
        named = [models.get(n) for n in monitor]
    except ProfileError as e:
        raise ProfileError(f"[monitor]: {e}") from None
    known = [models.get(n) for n in extract if n in models.profiles]
    out = [models.get(n) for n in roles] + named + known
    if not out:
        raise ProfileError(
            "no profile has a role or is named under [monitor]; name the profiles to check, or"
            " set roles under [roles] in aims.toml"
        )
    return list({p.name: p for p in out}.values())


@dataclass(frozen=True, slots=True)
class Check:
    """One test of a profile. `reasoning` is what the plain test's answer carried of the
    model's reasoning, None for the other tests and when no answer came."""

    profile: str
    name: str
    verdict: Verdict
    detail: str
    reasoning: ReasoningKind | None = None


def _prompt(text: str, **kw: object) -> Prompt:
    items = [Message(role="system", content="Answer briefly."), Message(role="user", content=text)]
    return Prompt.model_validate({"items": items, **kw})


async def check_profile(
    client: ModelClient,
    profile: Profile,
    *,
    measure: bool = False,
    on_check: Callable[[Check], None] | None = None,
) -> list[Check]:
    """Smoke tests of one provider: plain, non-streamed, tool round trip, structured output.
    With `measure` the profile takes the reasoning kind the plain test sees once the check
    passes, so a kind other than the profile's is no warning. `on_check` gets each test as it
    ends."""
    keep = profile.effort is None or profile.effort in LOW
    small = Overrides(max_output_tokens=2048) if keep else SMALL
    out: list[Check] = []
    seen: list[ReasoningKind] = []

    async def run(name: str, step: Callable[[], Awaitable[tuple[Verdict, str]]]) -> None:
        try:
            verdict, detail = await step()
        except ModelCallError as e:
            verdict, detail = "fail", str(e)
        kind = seen[0] if name == "plain" and seen else None
        out.append(Check(profile.name, name, verdict, detail, kind))
        if on_check is not None:
            on_check(out[-1])

    async def call(p: Profile, prompt: Prompt) -> Reply:
        return await client.call(p, prompt, overrides=small)

    def failed(r: Reply, detail: str) -> str:
        """`detail`, or why `r` holds no answer when it stopped at the check's output cap."""
        sent = profile.apply(small)
        stopped = at_cap(r, sent.max_output_tokens)
        if stopped is None:
            return detail
        if sent.effort is None:
            change = (
                f"Profile {profile.name} sets no effort. With one set, the check asks for low"
                " or less."
            )
        else:
            change = f"It reasoned that long at effort {sent.effort}."
        return f"the answer {stopped}, the most the check allows. {change}"

    async def plain() -> tuple[Verdict, str]:
        r = await call(profile, _prompt("What is 17 + 25? Reply with the number only."))
        seen.append(r.reasoning_kind)
        if r.status != "completed" or "42" not in r.text:
            return "fail", failed(r, f"status {r.status}, text {r.text[:80]!r}")
        u = r.usage
        missing = [k for k, v in u.model_dump().items() if v is None]
        if missing:
            return "warn", f"usage lacks {', '.join(missing)}"
        detail = f"usage {u.input_tokens}/{u.cached_tokens}/{u.output_tokens}/{u.reasoning_tokens}"
        return _reasoning(profile, r, detail, measure)

    async def unstreamed() -> tuple[Verdict, str]:
        p = profile.model_copy(update={"stream": not profile.stream})
        r = await call(p, _prompt("What is 6 times 7? Reply with the number only."))
        ok = r.status == "completed" and "42" in r.text
        mode = "streamed" if p.stream else "not streamed"
        if ok:
            return "ok", mode
        return "fail", f"{mode}: {failed(r, f'status {r.status}, {r.text[:80]!r}')}"

    async def tools() -> tuple[Verdict, str]:
        prompt = _prompt("What is the weather in Paris and in Rome? Use the tool.", tools=[WEATHER])
        r = await call(profile, prompt)
        if r.status != "completed" or not r.tool_calls:
            return "fail", failed(r, f"status {r.status}, no tool call, text {r.text[:80]!r}")
        first = r.tool_calls[0]
        try:
            json.loads(first.arguments)
        except ValueError:
            return "fail", f"arguments are not JSON: {first.arguments[:80]!r}"
        items = [*prompt.items, r.turn]
        items += [ToolOutput(call_id=c.id, output="18C and sunny") for c in r.tool_calls]
        r2 = await call(profile, prompt.model_copy(update={"items": items}))
        if r2.status != "completed":
            return "fail", f"round trip {failed(r2, f'status {r2.status}')}"
        calls = len(r.tool_calls)
        if profile.parallel_tool_calls is False and calls > 1:
            return "warn", f"{calls} calls in one turn with parallel_tool_calls off"
        return "ok", f"{calls} call(s), round trip {r2.status}"

    async def structured() -> tuple[Verdict, str]:
        if not profile.structured_output:
            return "warn", "not tried: the profile sets structured_output = false"
        prompt = _prompt("What is 12 + 30? Fill in the answer.", output_schema=VERDICT)
        r = await call(profile, prompt)
        try:
            value = json.loads(r.text)
        except ValueError:
            return "fail", failed(r, f"not JSON: {r.text[:80]!r}")
        if not isinstance(value, dict) or set(value) != {"answer", "sure"}:
            return "fail", f"does not match the schema: {r.text[:80]!r}"
        return ("ok", r.text) if value["answer"] == 42 else ("warn", f"wrong answer {r.text}")

    await run("plain", plain)
    await run("unstreamed", unstreamed)
    await run("tools", tools)
    await run("structured", structured)
    return out


def _reasoning(profile: Profile, r: Reply, detail: str, measure: bool) -> tuple[Verdict, str]:
    got = r.reasoning_kind
    if got == profile.reasoning:
        return "ok", f"{detail}, reasoning {got}"
    if measure:
        return "ok", f"{detail}, reasoning {got}, set once the check passes"
    if got == "none" and profile.reasoning == "summary":
        return "ok", f"{detail}, no summary for a short answer"
    return "warn", f"{detail}, reasoning {got}, profile says {profile.reasoning}"


async def record_check(
    store: EventStore,
    models: ModelsConfig,
    chosen: Sequence[Profile],
    *,
    run_id: str | None = None,
    on_check: Callable[[Check], None] | None = None,
    on_retry: Callable[[Reply, float], None] | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
    measure: bool = False,
) -> tuple[str, list[Check]]:
    """Check each profile in `chosen`, recorded as a `models.check` run. `measure` and
    `on_check` are as for check_profile, `on_retry` as for ModelClient."""
    config = {"models": models.snapshot(p.name for p in chosen)}
    started = RunStarted(
        scenario="models.check", oversight="observe", config=config, kind="models.check"
    )
    run_id = await store.create_run(started, run_id=run_id)
    checks: list[Check] = []
    status: RunStatus = "failed"
    reason = None
    try:
        # a measured reasoning kind is what the check is for, so the client does not warn of it
        async with ModelClient(
            store,
            run_id,
            models,
            transport=transport,
            warn_reasoning=not measure,
            on_retry=on_retry,
        ) as client:
            for profile in chosen:
                found = await check_profile(client, profile, measure=measure, on_check=on_check)
                await store.append(
                    run_id,
                    [
                        Draft(
                            ModelChecked(
                                profile=c.profile,
                                name=c.name,
                                verdict=c.verdict,
                                detail=c.detail,
                                reasoning=c.reasoning,
                            )
                        )
                        for c in found
                    ],
                )
                checks += found
        status = "failed" if any(c.verdict == "fail" for c in checks) else "completed"
    except asyncio.CancelledError:
        status, reason = "cancelled", "cancelled before the checks finished"
        raise
    except Exception as e:
        reason = f"{type(e).__name__}: {e}"
        raise
    finally:
        # The seal lands even when a second cancel, such as another Ctrl-C, comes meanwhile.
        await settle(store.append(run_id, [Draft(RunFinished(status=status, reason=reason))]))
    return run_id, checks
