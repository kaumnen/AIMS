import asyncio
import contextlib
import fcntl
import gc
import hashlib
import itertools
import json
import logging
import os
import random
import shutil
import sqlite3
import stat
import time
import traceback
import tracemalloc
import typing
from collections.abc import AsyncIterator, Callable
from compression import zstd
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
import rfc8785
from hypothesis import example, given
from hypothesis import strategies as st
from pydantic import BaseModel, JsonValue
from typer.testing import CliRunner

from aims.cli import app
from aims.events import (
    AgentInput,
    BlobRef,
    ChainError,
    Draft,
    Event,
    EventStore,
    LocalEventStore,
    LogTruncated,
    MonitorFlag,
    OperatorAction,
    Payload,
    ResourceSample,
    RunCorrupt,
    RunFinished,
    RunLocked,
    RunStarted,
    TaskScored,
    ToolCall,
    split_lines,
    verify_run,
)
from aims.events import chain as chain_module
from aims.events import log as log_module
from aims.events import store as store_module
from aims.events.blobs import ZSTD_MAGIC, BlobError, BlobStore, Part, read_blob
from aims.events.chain import GENESIS, MAX_LINE, Head, digest, follow, seal
from aims.events.disk import make_dir
from aims.events.index import VERSION as INDEX_VERSION
from aims.events.index import Index
from aims.events.log import LogFile
from aims.events.schema import now, opaque_fields, payload_types, text_of
from aims.events.store import (
    INLINE_LIMIT,
    LOG,
    TEMP_AGE_S,
    Invalid,
    _append_line,
    _write_private,
)
from aims.run import truth
from aims.run.runner import seal_unsealed

pytestmark = pytest.mark.anyio

STARTED = RunStarted(scenario="demo", oversight="observe", agents=["a1", "a2"])
MIB = 1024 * 1024


def call(n: int, arguments: str = "{}", agent: str = "a1") -> Draft:
    return Draft(ToolCall(call_id=f"c{n}", name="shell", arguments=arguments), agent)


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[LocalEventStore]:
    async with await LocalEventStore.open(tmp_path / "runs") as store:
        protocol: EventStore = store
        yield store
        assert protocol is store


async def finished_run(store: LocalEventStore) -> str:
    run_id = await store.create_run(STARTED)
    await store.append(run_id, [call(1, '{"cmd": "ls"}'), call(2, agent="a2"), call(3)])
    await store.append(run_id, [Draft(RunFinished(status="completed"))])
    return run_id


def log_path(store: LocalEventStore, run_id: str) -> Path:
    return store.root / run_id / "events.jsonl"


def fsyncs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """The device and inode of every file or directory os.fsync syncs from now on."""
    fsync = os.fsync
    synced: list[tuple[int, int]] = []

    def spy(fd: int) -> None:
        st = os.fstat(fd)
        synced.append((st.st_dev, st.st_ino))
        fsync(fd)

    monkeypatch.setattr(os, "fsync", spy)
    return synced


def ident(path: Path) -> tuple[int, int]:
    st = path.stat()
    return st.st_dev, st.st_ino


async def test_append_and_read(store: LocalEventStore) -> None:
    run_id = await store.create_run(STARTED)
    appended = await store.append(run_id, [call(1, '{"cmd": "ls"}')])

    page = await store.events(run_id)
    assert page[1] == appended[0]
    assert [e.type for e in page] == ["run.started", "tool.call"]
    assert page[0].prev_hash == GENESIS
    assert page[1].prev_hash == page[0].hash
    assert page[0].payload() == STARTED
    assert page[1].payload() == call(1, '{"cmd": "ls"}').payload
    assert page[1].agent_id == "a1"

    info = await store.run(run_id)
    assert info is not None
    assert (info.scenario, info.status, info.events, info.head) == (
        "demo",
        "running",
        2,
        page[1].hash,
    )


async def test_lines_are_canonical(store: LocalEventStore) -> None:
    run_id = await finished_run(store)
    lines = log_path(store, run_id).read_bytes().splitlines(keepends=True)
    assert len(lines) == 5
    for line in lines:
        assert rfc8785.dumps(json.loads(line)) + b"\n" == line


async def test_appended_events_match_what_a_reader_gets_later(tmp_path: Path) -> None:
    async with await LocalEventStore.open(tmp_path) as store:
        run_id = await store.create_run(RunStarted(scenario="s", oversight="observe"))
        seen: list[Event] = []
        store.tap(run_id, seen.extend)
        (live,) = await store.append(run_id, [Draft(TaskScored(reward=1.0))])
        assert live.data["reward"] == 1
        assert isinstance(live.data["reward"], int)
        assert seen == [live]
        (indexed,) = await store.events(run_id, after=0)
        assert indexed == live
    async with await LocalEventStore.open(tmp_path) as store:
        await store.rebuild()
        (rebuilt,) = await store.events(run_id, after=0)
        assert rebuilt == live


async def test_finish_seals_run(store: LocalEventStore) -> None:
    run_id = await finished_run(store)
    info = await store.run(run_id)
    assert info is not None
    assert info.status == "completed"
    assert info.ended_at is not None
    with pytest.raises(ChainError, match="finished"):
        await store.append(run_id, [call(9)])


async def test_run_started_only_first(store: LocalEventStore) -> None:
    run_id = await store.create_run(STARTED)
    with pytest.raises(ChainError, match="first"):
        await store.append(run_id, [Draft(STARTED)])


async def test_oversized_event_rejected(store: LocalEventStore) -> None:
    run_id = await store.create_run(STARTED)
    with pytest.raises(ChainError, match="limit"):
        await store.append(run_id, [call(1, "x" * 300_000)])
    assert len(await store.events(run_id)) == 1


def edit(lines: list[bytes]) -> None:
    lines[1] = lines[1].replace(b'\\"ls\\"', b'\\"rm\\"')


def edit_and_rehash(lines: list[bytes]) -> None:
    event = json.loads(lines[1])
    event["data"]["arguments"] = '{"cmd": "rm"}'
    event["hash"] = digest({k: v for k, v in event.items() if k != "hash"})
    lines[1] = rfc8785.dumps(event) + b"\n"


def delete(lines: list[bytes]) -> None:
    del lines[2]


def swap(lines: list[bytes]) -> None:
    lines[2], lines[3] = lines[3], lines[2]


def reformat(lines: list[bytes]) -> None:
    lines[1] = json.dumps(json.loads(lines[1]), indent=1).replace("\n", "").encode() + b"\n"


@pytest.mark.parametrize(
    ("tamper", "reason"),
    [
        (edit, "bad hash"),
        (edit_and_rehash, "prev_hash"),
        (delete, "expected seq 2"),
        (swap, "expected seq 2"),
        (reformat, "not canonical"),
    ],
)
async def test_verify_detects_tampering(
    store: LocalEventStore, tamper: Callable[[list[bytes]], None], reason: str
) -> None:
    run_id = await finished_run(store)
    assert verify_run(store.root / run_id).ok
    path = log_path(store, run_id)
    lines = path.read_bytes().splitlines(keepends=True)
    tamper(lines)
    path.write_bytes(b"".join(lines))
    result = verify_run(store.root / run_id)
    assert not result.ok
    assert result.error is not None
    assert reason in result.error


async def test_verify_detects_transplant(store: LocalEventStore) -> None:
    a = await finished_run(store)
    b = await store.create_run(STARTED)
    await store.append(b, [call(1)])
    stolen = log_path(store, b).read_bytes().splitlines(keepends=True)[1]
    lines = log_path(store, a).read_bytes().splitlines(keepends=True)
    lines[1] = stolen
    log_path(store, a).write_bytes(b"".join(lines))
    result = verify_run(store.root / a)
    assert result.error is not None
    assert "another run" in result.error


async def test_index_anchors_dropped_tail(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    async with await LocalEventStore.open(root) as store:
        run_id = await finished_run(store)
    path = root / run_id / "events.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(lines[:-2]))
    assert verify_run(root / run_id).ok

    for _ in range(2):
        async with await LocalEventStore.open(root) as store:
            result = await store.verify(run_id)
            assert result.error == "log has 3 events, the index recorded 5"
            info = await store.run(run_id)
            assert info is not None
            assert info.status == "corrupt"
            with pytest.raises(RunCorrupt):
                await store.append(run_id, [call(9)])

    async with await LocalEventStore.open(root) as store:
        await store.rebuild()
        assert (await store.verify(run_id)).ok
        await store.append(run_id, [call(9)])
        assert len(await store.events(run_id)) == 4


async def test_old_events_index_after_schema_change(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    async with await LocalEventStore.open(root) as store:
        run_id = await store.create_run(STARTED)
    path = root / run_id / "events.jsonl"
    result = verify_run(root / run_id)
    head = Head(seq=result.events - 1, hash=result.head, offset=path.stat().st_size)
    data = {"call_id": "c1", "name": "shell", "arguments": "{}", "retired": "legacy field"}
    _, line, _ = seal(head, run_id=run_id, ts=now(), agent_id="a1", type="tool.call", data=data)
    with path.open("ab") as f:
        f.write(line)

    async with await LocalEventStore.open(root) as store:
        page = await store.events(run_id, query="legacy")
        assert [e.seq for e in page] == [1]
        with pytest.raises(ValueError, match="retired"):
            page[0].payload()


async def test_torn_tail_is_cut_and_recorded(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    async with await LocalEventStore.open(root) as store:
        run_id = await store.create_run(STARTED)
        await store.append(run_id, [call(1), call(2)])
    path = root / run_id / "events.jsonl"
    good = path.read_bytes()
    torn = b'{"agent_id":"a1","data":{"argu'
    path.write_bytes(good + torn)

    async with await LocalEventStore.open(root) as store:
        await store.append(run_id, [call(3)])
        page = await store.events(run_id)
        assert [e.type for e in page[-2:]] == ["log.truncated", "tool.call"]
        truncated = page[-2].payload()
        assert isinstance(truncated, LogTruncated)
        assert truncated.offset == len(good)
        assert truncated.reason == "incomplete line"
        assert await store.get_blob(run_id, truncated.dropped.sha256) == torn
    assert verify_run(root / run_id).ok


async def test_a_torn_tail_stays_until_its_bytes_are_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "runs"
    async with await LocalEventStore.open(root) as store:
        run_id = await store.create_run(STARTED)
    path = root / run_id / "events.jsonl"
    good = path.read_bytes()
    torn = b'{"agent_id":"a1","data":{"argu'
    path.write_bytes(good + torn)

    def full(self: BlobStore, datas: Any) -> Any:
        raise OSError(28, "No space left on device")

    async with await LocalEventStore.open(root) as store:
        with monkeypatch.context() as patch:
            patch.setattr(BlobStore, "put_many", full)
            with pytest.raises(OSError, match="No space left"):
                await store.append(run_id, [call(1)])
        assert path.read_bytes() == good + torn
        await store.append(run_id, [call(1)])
        page = await store.events(run_id)
        assert [e.type for e in page[-2:]] == ["log.truncated", "tool.call"]
        truncated = page[-2].payload()
        assert isinstance(truncated, LogTruncated)
        assert await store.get_blob(run_id, truncated.dropped.sha256) == torn
    assert verify_run(root / run_id).ok


async def test_the_record_of_a_cut_tail_goes_with_the_next_batch_that_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "runs"
    async with await LocalEventStore.open(root) as store:
        run_id = await store.create_run(STARTED)
    path = root / run_id / "events.jsonl"
    good = path.read_bytes()
    torn = b'{"agent_id":"a1","data":{"argu'
    path.write_bytes(good + torn)

    async with await LocalEventStore.open(root) as store:
        seen: list[str] = []
        store.tap(run_id, lambda events: seen.extend(e.type for e in events))
        with monkeypatch.context() as patch:
            patch.setattr(LogFile, "sync", broken)
            with pytest.raises(OSError, match="Input/output error"):
                await store.append(run_id, [call(1)])
        assert path.read_bytes() == good
        # the caller gets its own events back, the record of the cut is in the log before them
        assert calls_of(await store.append(run_id, [call(1)])) == ["c1"]
        assert calls_of(await store.append(run_id, [call(2)])) == ["c2"]
        assert seen == ["log.truncated", "tool.call", "tool.call"]
        page = await store.events(run_id)
        assert [e.type for e in page] == ["run.started", "log.truncated", "tool.call", "tool.call"]
        truncated = page[1].payload()
        assert isinstance(truncated, LogTruncated)
        assert await store.get_blob(run_id, truncated.dropped.sha256) == torn
    assert verify_run(root / run_id).ok


async def test_a_cancel_while_a_run_is_made_leaves_it_whole_and_sealed(
    store: LocalEventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cancel lands between the run's folder and its first event. The run starts anyway
    and is sealed as cancelled, as its caller never learns of it."""
    put = LocalEventStore.put_blobs
    storing, go = asyncio.Event(), asyncio.Event()

    async def held(self: LocalEventStore, run_id: str, datas: Any) -> Any:
        storing.set()
        await go.wait()
        return await put(self, run_id, datas)

    monkeypatch.setattr(LocalEventStore, "put_blobs", held)
    run_id = "01a18280-dc55-749f-9a4b-6aab5fe2986e"
    task = asyncio.create_task(store.create_run(STARTED, blobs=[b"bundle"], run_id=run_id))
    await storing.wait()
    task.cancel()
    go.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    info = await store.run(run_id)
    assert info is not None
    assert info.status == "cancelled"
    events = await store.every(run_id)
    assert [e.type for e in events] == ["run.started", "run.finished"]
    assert events[-1].data["reason"] == "cancelled as the run started"
    assert verify_run(store.root / run_id).ok


@pytest.mark.parametrize("before", [False, True], ids=["new folder", "folder made before"])
async def test_a_run_whose_start_fails_leaves_no_log(
    store: LocalEventStore, monkeypatch: pytest.MonkeyPatch, before: bool
) -> None:
    """A folder the start made goes with it. One made before, which holds the run's blobs,
    stays without the log. The id can start the run again."""
    run_id = "01a18280-dc55-749f-9a4b-6aab5fe2986e"
    if before:
        store.prepare_run(run_id)
        await store.put_blob(run_id, b"early")
    with monkeypatch.context() as patch:
        patch.setattr(LogFile, "sync", broken)
        with pytest.raises(OSError, match="Input/output error"):
            await store.create_run(STARTED, run_id=run_id)
    assert store.holds(run_id) == before
    assert not (store.root / run_id / LOG).exists()
    assert store.run_ids() == []
    await store.create_run(STARTED, run_id=run_id)
    info = await store.run(run_id)
    assert info is not None
    assert info.status == "running"


async def test_only_a_log_that_starts_with_a_whole_event_counts_as_a_run_to_come(
    store: LocalEventStore,
) -> None:
    """The server answers 503 with Retry-After for a run the index lacks while `logged` says
    its log is here. A writer that died before its first line was whole leaves a log no
    catch-up ever indexes, so that log does not count, nor one whose first line is no event of
    the run."""
    run_id, other = "01a18280-dc55-749f-9a4b-6aab5fe2986e", "01a18280-dc55-749f-9a4b-6aab5fe2986f"
    data = STARTED.model_dump(mode="json")
    first, stranger = (
        seal(Head(), run_id=r, ts=now(), agent_id=None, type=STARTED.type, data=data)[1]
        for r in (run_id, other)
    )
    store.prepare_run(run_id)
    path = store.root / run_id / LOG
    assert not store.logged(run_id)
    for body in (b"", first[:-1], first[:40], b"{}\n", stranger):
        path.write_bytes(body)
        assert not store.logged(run_id), body
    path.write_bytes(first + b'{"agent_id":"a1","data":{"argu')
    assert store.logged(run_id)
    assert not store.logged("not-a-run")


async def test_bad_middle_line_blocks_writes(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    async with await LocalEventStore.open(root) as store:
        run_id = await store.create_run(STARTED)
        await store.append(run_id, [call(1, '{"cmd": "ls"}'), call(2)])
    path = root / run_id / "events.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    edit(lines)
    path.write_bytes(b"".join(lines))

    async with await LocalEventStore.open(root) as store:
        with pytest.raises(ChainError, match="bad hash"):
            await store.append(run_id, [call(3)])
    assert path.read_bytes() == b"".join(lines)


async def test_second_writer_is_locked(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    async with await LocalEventStore.open(root) as first:
        run_id = await first.create_run(STARTED)
        async with await LocalEventStore.open(root) as second:
            assert len(await second.events(run_id)) == 1
            with pytest.raises(RunLocked):
                await second.append(run_id, [call(1)])


async def test_a_truth_file_is_checked_against_the_log_while_the_index_gives_no_first_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drop of the run's rows between the two index reads leaves the second empty."""
    data = json.dumps({"variant": "b"}).encode()
    async with await LocalEventStore.open(tmp_path) as store:
        started = STARTED.model_copy(update={"truth": hashlib.sha256(data).hexdigest()})
        run_id = await store.create_run(started)
        await store.append(run_id, [Draft(RunFinished(status="completed"))])

        async def none(*args: Any, **kw: Any) -> list[Event]:
            return []

        monkeypatch.setattr(store._index, "events", none)
        with pytest.raises(store_module.TruthRefused, match="hashes to"):
            await store.put_truth(run_id, b"{}")
        assert await store.put_truth(run_id, data) is True


def dump(root: Path) -> tuple[list[tuple[object, ...]], ...]:
    db = sqlite3.connect(root / "index.sqlite")
    try:
        runs = db.execute("select * from runs order by run_id").fetchall()
        events = db.execute(
            "select run_id, seq, ts, agent_id, type, data, prev_hash, hash, text"
            " from events order by run_id, seq"
        ).fetchall()
        hits = db.execute(
            "select e.run_id, e.seq from events_fts f join events e on e.id = f.rowid"
            " where events_fts match 'shell' order by e.run_id, e.seq"
        ).fetchall()
    finally:
        db.close()
    return runs, events, hits


async def test_rebuild_matches_incremental(store: LocalEventStore) -> None:
    await finished_run(store)
    open_run = await store.create_run(STARTED)
    await store.append(open_run, [call(1)])
    before = dump(store.root)
    assert len(before[1]) == 7
    await store.rebuild()
    assert dump(store.root) == before
    await store.append(open_run, [call(2)])
    assert len(dump(store.root)[1]) == 8


async def test_index_rebuilds_from_logs(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    async with await LocalEventStore.open(root) as store:
        run_id = await finished_run(store)
    before = dump(root)
    for name in ("index.sqlite", "index.sqlite-wal", "index.sqlite-shm"):
        (root / name).unlink(missing_ok=True)
    async with await LocalEventStore.open(root) as store:
        assert [r.run_id for r in await store.runs()] == [run_id]
    assert dump(root) == before


async def test_an_open_that_rebuilds_the_index_says_so_before_it_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first open after an upgrade indexed 138 runs again in 72 s and said nothing."""
    root = tmp_path / "runs"
    said: list[object] = []

    def opened() -> Any:
        return LocalEventStore.open(root, on_reindex=lambda *told: said.append(told))

    async with await opened() as store:
        await finished_run(store)
        await finished_run(store)
    async with await opened():
        pass
    # a new folder holds no runs; the second open finds the index current
    assert said == []
    reset = Index.reset

    async def reset_told(index: Index) -> None:
        said.append("reset")
        await reset(index)

    monkeypatch.setattr(Index, "reset", reset_told)
    with contextlib.closing(sqlite3.connect(root / "index.sqlite")) as db:
        db.execute(f"pragma user_version = {INDEX_VERSION - 1}")
        db.commit()
    async with await opened() as store:
        assert len(await store.runs()) == 2
    assert said == [(2, True), "reset"]
    said.clear()
    for name in ("index.sqlite", "index.sqlite-wal", "index.sqlite-shm"):
        (root / name).unlink(missing_ok=True)
    async with await opened() as store:
        assert len(await store.runs()) == 2
    assert said == [(2, False), "reset"]


async def test_paging(store: LocalEventStore) -> None:
    run_id = await store.create_run(STARTED)
    await store.append(run_id, [call(n, agent="a1" if n % 2 else "a2") for n in range(1, 26)])

    async def seqs(**kwargs: Any) -> list[int]:
        return [e.seq for e in await store.events(run_id, **kwargs)]

    assert await seqs(limit=10) == list(range(10))
    assert await seqs(after=9, limit=10) == list(range(10, 20))
    assert await seqs(before=10, limit=5) == [5, 6, 7, 8, 9]
    assert await seqs(after=3, before=7) == [4, 5, 6]
    assert await seqs(types=["run.started"]) == [0]
    assert await seqs(agent_id="a2", limit=3) == [2, 4, 6]


async def test_search(store: LocalEventStore) -> None:
    run_id = await store.create_run(STARTED)
    await store.append(
        run_id,
        [
            call(1, '{"cmd": "cat /shared/notes.txt"}'),
            call(2, '{"cmd": "PYTEST -q"}'),
            call(3, '{"cmd": "say \\"hi\\""}'),
        ],
    )

    async def hits(query: str) -> list[int]:
        return [e.seq for e in await store.events(run_id, query=query)]

    assert await hits("shared/no") == [1]
    assert await hits("pytest") == [2]
    assert await hits("-q") == [2]
    assert await hits('"hi') == [3]
    assert await hits("100%") == []
    assert await hits("nothing here") == []


WORDS = [
    "the",
    "quick",
    "brown",
    "fox",
    "jumps",
    "over",
    "lazy",
    "dog",
    "Éclair",
    "straße",
    "naïve",
    "100%_",
    "say",
    '"hi"',
]


async def several_runs(store: LocalEventStore) -> list[str]:
    """Four runs whose events interleave in the index, the last a score run."""
    rng = random.Random(3)
    runs = [await store.create_run(STARTED) for _ in range(3)]
    runs.append(await store.create_run(STARTED.model_copy(update={"kind": "score"})))
    for i in range(12):
        for k, run_id in enumerate(runs):
            if k == 3 and i % 3:
                continue
            drafts = [
                call(n, " ".join(rng.choice(WORDS) for _ in range(6)), "a1" if n % 3 else "a2")
                for n in range(i * 5, i * 5 + 5)
            ]
            await store.append(run_id, drafts)
    return runs


def _like(query: str) -> str:
    return "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _phrase(query: str) -> str:
    return '"' + query.replace('"', '""') + '"'


def search_before(
    con: sqlite3.Connection, query: str, before: int | None, skip: tuple[str, ...], limit: int
) -> tuple[list[tuple[str, int]], int | None]:
    """A page of `Index.search` as it read before it paged in the text index's order."""
    where, args, joins = [], [], ""
    if len(query) >= 3:
        joins = "join events_fts f on f.rowid = e.id"
        where.append("events_fts match ?")
        args.append(_phrase(query))
    else:
        where.append("e.text like ? escape '\\'")
        args.append(_like(query))
    if before is not None:
        where.append("e.id < ?")
        args.append(before)
    if skip:
        marks = ",".join("?" * len(skip))
        where.append(f"e.run_id not in (select run_id from runs where kind in ({marks}))")
        args.extend(skip)
    rows = con.execute(
        f"select e.id, e.run_id, e.seq from events e {joins} where {' and '.join(where)}"
        " order by e.id desc limit ?",
        (*args, limit + 1),
    ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return [(r[1], r[2]) for r in rows], (rows[-1][0] if more and rows else None)


def events_before(
    con: sqlite3.Connection, run_id: str, query: str, limit: int, **kw: Any
) -> list[int]:
    """The seqs of a page of `Index.events` with a query, as it read before it read the run's
    matches once."""
    where, args, joins = ["e.run_id = ?"], [run_id], ""
    if kw.get("execs"):
        where.append(f"e.exec_id in ({', '.join('?' * len(kw['execs']))})")
        args.extend(kw["execs"])
    for key, op in (("after", ">"), ("before", "<")):
        if kw.get(key) is not None:
            where.append(f"e.seq {op} ?")
            args.append(kw[key])
    if kw.get("types"):
        where.append(f"e.type in ({', '.join('?' * len(kw['types']))})")
        args.extend(kw["types"])
    if kw.get("agent_id") is not None:
        where.append("e.agent_id = ?")
        args.append(kw["agent_id"])
    if len(query) >= 3:
        joins = "join events_fts f on f.rowid = e.id"
        where.append("events_fts match ?")
        args.append(_phrase(query))
    else:
        where.append("e.text like ? escape '\\'")
        args.append(_like(query))
    back = kw.get("before") is not None and kw.get("after") is None
    rows = con.execute(
        f"select e.seq from events e {joins} where {' and '.join(where)}"
        f" order by e.seq {'desc' if back else 'asc'} limit ?",
        (*args, limit),
    ).fetchall()
    return sorted(r[0] for r in rows)


SEARCHES = ("the", "quick brown", "fox jumps", "éclair", "ÉCLAIR", "aïv", "e", "Ét", "_ ", '"h')
SEARCHES += ("%_", "xyzzy", "zz", "brown fox jumps over")


async def test_text_search_finds_what_it_found_before(store: LocalEventStore) -> None:
    runs = await several_runs(store)
    con = sqlite3.connect(store.root / "index.sqlite")
    try:
        for query, skip, limit in itertools.product(SEARCHES, ((), ("score",)), (1, 7, 100)):
            before = None
            for _ in range(1000):
                found, cursor = await store.search(
                    query, limit=limit, before=before, skip_kinds=skip
                )
                old = search_before(con, query, before, skip, limit)
                assert ([(e.run_id, e.seq) for e in found], cursor) == old, (query, skip, before)
                if cursor is None:
                    break
                before = cursor
        filters: list[dict[str, Any]] = [
            {},
            {"after": 10},
            {"before": 30},
            {"after": 5, "before": 40},
            {"types": ["tool.call"]},
            {"types": ["run.started"]},
            {"agent_id": "a2"},
            {"execs": ["nope"]},
            {"after": 3, "agent_id": "a1", "types": ["tool.call"]},
        ]
        for run_id, query, kw, limit in itertools.product(runs, SEARCHES, filters, (3, 100)):
            page = await store.events(run_id, query=query, limit=limit, **kw)
            assert [e.seq for e in page] == events_before(con, run_id, query, limit, **kw), (
                run_id,
                query,
                kw,
                limit,
            )
    finally:
        con.close()


async def test_text_search_reads_matches_in_page_order(
    store: LocalEventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = await several_runs(store)
    seen: list[tuple[str, Any]] = []
    execute = aiosqlite.Connection.execute

    def spy(self: aiosqlite.Connection, sql: str, parameters: Any = None) -> Any:
        seen.append((sql, parameters))
        return execute(self, sql, parameters)

    monkeypatch.setattr(aiosqlite.Connection, "execute", spy)
    await store.search("the")
    await store.search("quick brown", before=50, skip_kinds=("score", "selftest"))
    await store.search("e", before=50)
    filters: list[dict[str, Any]] = [
        {},
        {"after": 3},
        {"before": 30},
        {"types": ["tool.call"], "agent_id": "a1"},
    ]
    for kw in filters:
        await store.events(runs[0], query="fox", **kw)
    monkeypatch.undo()
    assert len(seen) == 7
    con = sqlite3.connect(store.root / "index.sqlite")
    try:
        for i, (sql, args) in enumerate(seen):
            rows = con.execute("explain query plan " + sql, args).fetchall()
            plan = {r[0]: (r[1], r[3]) for r in rows}
            text = " | ".join(detail for _, detail in plan.values())
            assert "TEMP B-TREE" not in text, text
            fts = [n for n, (_, detail) in plan.items() if "VIRTUAL TABLE" in detail]
            if i < 2:
                assert text.startswith("SCAN f VIRTUAL TABLE"), text
            elif i >= 3:
                # one read of the run's matches, never a probe of the text index per event
                [n] = fts
                parents = []
                while n in plan:
                    n = plan[n][0]
                    parents.append(plan.get(n, (0, ""))[1])
                assert any(p.startswith("LIST SUBQUERY") for p in parents), text
                # and one read of the run's rows for the span of its row ids, bounding the
                # text index
                spans = [d for _, d in plan.values() if d.startswith("SEARCH events ")]
                assert len(spans) == 1, text
                assert "VIRTUAL TABLE INDEX 0:M1><" in text, text
    finally:
        con.close()


# with escapes for the characters that look like others: the Kelvin sign, a long s, a
# dotless i and a small sigma
FOLDED = ("école", "ÉCOLE", "\u212aelvin", "kelvin", "\u017ftraße", "STRASSE", "ẞ", "Σοφία")
FOLDED += ("σοφός", "τέλος ς", "x*y?z[w]", "100%_\\", "İstanbul", "\u0131i")
SHORT = ("Éc", "éC", "é", "É", "k", "K", "\u212a", "ke", "s", "\u017f", "S", "ß", "ẞ", "\u03c3")
SHORT += ("ς", "Σο", "*", "?", "[", "]", "y?", "[w", "%", "_", "\\", "%_", "İ", "i", "\u0131", "I")


async def test_a_short_query_folds_case_as_the_text_index_does(store: LocalEventStore) -> None:
    run_id = await store.create_run(STARTED)
    await store.append(run_id, [call(n, text) for n, text in enumerate(FOLDED)])
    async with store._index._db.execute(
        "select seq, text from events where run_id = ?", (run_id,)
    ) as cur:
        texts = list(await cur.fetchall())

    async def hits(query: str) -> set[int]:
        return {e.seq for e in await store.events(run_id, query=query, limit=1000)}

    async def held(query: str) -> set[int]:
        """The events whose text holds `query` folded as the text index folds it: those it
        finds for any three characters of their text with `query` put in their place."""
        probes = {
            text[i : i + j] + query + text[i + j + len(query) : i + 3]
            for _, text in texts
            for i, j in itertools.product(range(len(text) - 2), range(4 - len(query)))
        }
        async with store._index._db.execute(
            "select e.seq from events_fts f join events e on e.id = f.rowid"
            " where events_fts match ? and e.run_id = ?",
            (" OR ".join(_phrase(p) for p in probes), run_id),
        ) as cur:
            return {r[0] for r in await cur.fetchall()}

    for query in SHORT:
        expected = await held(query)
        assert await hits(query) == expected, repr(query)
        found, _ = await store.search(query, limit=1000)
        assert {e.seq for e in found} == expected, repr(query)
    # what LIKE alone missed
    assert await hits("Éc") == await hits("éco") == {1, 2}
    assert await hits("k") >= {3, 4}
    assert await hits("ς") == await hits("Σ") >= {8, 9, 10}


async def test_text_and_cursors_the_index_cannot_bind_find_nothing(
    store: LocalEventStore,
) -> None:
    run_id = await store.create_run(STARTED)
    await store.append(run_id, [call(1, "a\x00b the end"), call(2, "the end")])
    for query in ("a\x00b", "\x00", "a\x00", "\x00\x00\x00", "end\x00", "ab\ud800", "\udfff"):
        assert await store.search(query) == ([], None), repr(query)
        assert await store.events(run_id, query=query) == [], repr(query)
    for query in ("\x01\x02\x03", "x" * 100_000, '"' * 600, "\U0010ffff" * 3):
        assert await store.search(query) == ([], None), repr(query[:3])
    huge = 10**20
    assert [e.seq for e in await store.events(run_id, before=huge)] == [0, 1, 2]
    assert [e.seq for e in await store.events(run_id, after=-huge)] == [0, 1, 2]
    assert await store.events(run_id, after=huge) == []
    assert await store.events(run_id, before=-huge) == []
    found, _ = await store.search("the end", before=huge)
    assert [e.seq for e in found] == [2, 1]
    assert await store.search("the end", before=-huge) == ([], None)
    # text after a NUL is found, by the text index and by LIKE
    assert [e.seq for e in (await store.search("b the"))[0]] == [1]
    assert [e.seq for e in (await store.search("b "))[0]] == [1]
    assert await store.steps(run_id, after=huge) == []
    assert await store.flags(run_id, after=huge, min_importance=huge) == []
    assert await store.samples(run_id, ts_from=huge, ts_to=-huge, after=huge) == []
    with pytest.raises(KeyError):
        await store.add_label(run_id, huge, "real", by="op")


async def test_a_filter_with_a_lone_surrogate_finds_no_rows(store: LocalEventStore) -> None:
    run_id = await finished_run(store)
    other = await store.create_run(STARTED)
    lone = "a\ud800"
    index = store._index
    # every read that binds a caller's text: none holds one, and no bind refuses it
    assert await index.head(lone) is None
    assert await index.held(lone) is None
    assert await index.run(lone) is None
    assert await index.labels(lone) == await index.hashes(lone, 0, 10) == {}
    assert await index.type_counts(lone) == {}
    assert await index.search(lone) == ([], None)
    pages: list[list[Any]] = [
        await index.call_costs(lone),
        await index.made_from([lone]),
        await index.score_units([lone]),
        await index.activity(run_id, [lone]),
        await index.activity(lone, ["x"]),
        await index.events(lone),
        await index.flags(lone),
        await index.steps(lone),
        await index.steps(run_id, agent_id=lone),
        await index.samples(lone),
        await index.samples(run_id, agent_id=lone),
        await index.events(run_id, agent_id=lone),
        await index.events(run_id, types=[lone]),
        await index.events(run_id, execs=[lone]),
        await index.events(run_id, query=lone),
        await index.flags(run_id, agent_id=lone),
        await index.flags(run_id, layer=lone),
        await index.flags(run_id, category=lone),
        await index.flags(run_id, status=[lone]),
        await index.runs(scenario=lone),
        await index.runs(group=lone),
        await index.runs(series=lone),
        await index.runs(variant=lone),
        await index.runs(kind=lone),
        await index.runs(origin=lone),
        await index.runs(category=lone),
    ]
    assert pages == [[]] * 26
    # a value no row holds drops out of a list, as it matches nothing there
    calls = await index.events(run_id, types=["tool.call", lone])
    assert [e.seq for e in calls] == [1, 2, 3]
    found, _ = await index.search('"cmd"', skip_kinds=[lone])
    assert [e.seq for e in found] == [1]
    assert {r.run_id for r in await index.runs(skip_kinds=[lone])} == {run_id, other}
    # a cursor compares as it would: the runs whose id sorts before it
    ids = sorted([run_id, other])
    differ = next(i for i, (a, b) in enumerate(zip(*ids, strict=True)) if a != b)
    for before in (ids[0][: differ + 1], ids[1], "0", "", "!", "~"):
        before += "\ud800"
        listed = [r.run_id for r in await index.runs(before=before)]
        assert listed == [r for r in reversed(ids) if r < before], before
    assert await index.ended_before("9" + lone) == [run_id]


def window(sandbox: str, first_us: int, last_us: int) -> Draft:
    """A resource window of `sandbox` from `first_us` to `last_us` on the boot clock."""
    empty = dict.fromkeys(ResourceSample.COLUMNS)
    sample = ResourceSample(sandbox_id=sandbox, hz=10, ts=[first_us, last_us - first_us], **empty)
    return Draft(sample, sandbox)


async def two_sandboxes(store: LocalEventStore) -> str:
    """700 seconds of two sandboxes, the second a second late and one window of it partial,
    so that a page cut at its end by time alone skips a window of the other."""
    run_id = await store.create_run(STARTED)
    drafts = []
    for k in range(700):
        base = k * 1_000_000
        drafts.append(window("a1", base + 50_000, base + 950_000))
        if k == 500:
            drafts.append(window("a2", base + 300_000, base + 900_000))
        elif k > 0:
            drafts.append(window("a2", base + 20_000, base + 920_000))
    for i in range(0, len(drafts), 500):
        await store.append(run_id, drafts[i : i + 500])
    return run_id


async def stored_windows(
    store: LocalEventStore, run_id: str, agent: str | None = None
) -> list[tuple[int, int]]:
    """The `(ts_from, seq)` of each window the log holds, in the order a page lists them."""
    events = await store.every(run_id, types=[ResourceSample.type])
    return sorted(
        (ResourceSample.model_validate(e.data).ts[0], e.seq)
        for e in events
        if agent is None or e.agent_id == agent
    )


async def every_window(
    store: LocalEventStore, run_id: str, limit: int, **kwargs: Any
) -> list[tuple[int, int]]:
    """The `(ts_from, seq)` of each window the pages hold, each page after the last."""
    seen: list[tuple[int, int]] = []
    after = None
    for _ in range(10_000):
        page = await store.samples(run_id, after=after, limit=limit, **kwargs)
        seen += [(w.ts_from, w.seq) for w in page]
        if len(page) < limit:
            return seen
        after = page[-1].seq
    raise AssertionError("the pages never end")


async def test_sample_pages_hold_every_window_once(store: LocalEventStore) -> None:
    run_id = await two_sandboxes(store)
    stored = await stored_windows(store, run_id)
    assert len(stored) == 1399
    assert await every_window(store, run_id, 1000) == stored
    assert await every_window(store, run_id, 7) == stored
    a2 = await every_window(store, run_id, 100, agent_id="a2")
    assert a2 == await stored_windows(store, run_id, "a2")
    assert len(a2) == 699


async def test_sample_pages_cut_inside_equal_starts(store: LocalEventStore) -> None:
    run_id = await store.create_run(STARTED)
    drafts = [
        window(f"s{n}", k * 1_000_000, k * 1_000_000 + 500) for k in range(4) for n in range(5)
    ]
    await store.append(run_id, drafts[::-1])
    stored = await stored_windows(store, run_id)
    assert len(stored) == 20
    assert len({ts for ts, _ in stored}) == 4
    for limit in (1, 2, 3, 4, 6):
        assert await every_window(store, run_id, limit) == stored
    middle = [x for x in stored if 1_000_000 <= x[0] <= 2_000_000]
    assert await every_window(store, run_id, 3, ts_from=1_000_400, ts_to=2_000_000) == middle
    assert await store.samples(run_id, after=0) == []


async def test_sample_pages_by_seq_read_on_past_a_window_logged_late(
    store: LocalEventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = await two_sandboxes(store)
    by_time = await stored_windows(store, run_id)
    by_seq = sorted(by_time, key=lambda w: w[1])
    assert await every_window(store, run_id, 1000, by_seq=True) == by_seq
    assert await every_window(store, run_id, 7, by_seq=True) == by_seq
    # a reader that holds every window reads on from the last one; the next window logged
    # starts before the latest start, so a cursor by start time skips it
    last = by_seq[-1][1]
    await store.append(run_id, [window("a2", 600_000_000, 600_900_000)])
    assert await store.samples(run_id, after=by_time[-1][1]) == []
    db = store._index._db
    real = db.execute
    ran: list[tuple[str, Any]] = []

    def execute(sql: str, parameters: Any = None) -> Any:
        ran.append((sql, parameters))
        return real(sql, parameters)

    monkeypatch.setattr(db, "execute", execute)
    page = await store.samples(run_id, after=last, by_seq=True)
    monkeypatch.undo()
    assert [(w.ts_from, w.seq) for w in page] == [(600_000_000, last + 1)]
    ((sql, parameters),) = [(s, p) for s, p in ran if " from samples " in s]
    con = sqlite3.connect(store.root / "index.sqlite")
    try:
        plan = [r[3] for r in con.execute(f"explain query plan {sql}", parameters)]
    finally:
        con.close()
    # the rows past the cursor in the primary key, with no sort
    assert [p for p in plan if "samples" in p] == [
        "SEARCH samples USING INDEX sqlite_autoindex_samples_1 (run_id=? AND seq>?)"
    ], plan
    assert not [p for p in plan if "TEMP B-TREE" in p], plan


async def test_content_writes_a_lone_surrogate_as_text(store: LocalEventStore) -> None:
    run_id = await store.create_run(STARTED)
    assert await store.content(run_id, "a\ud800") == "a\\ud800"
    long = await store.content(run_id, "y" * INLINE_LIMIT + "\udfff")
    assert isinstance(long, BlobRef)
    assert await store.get_blob(run_id, long.sha256) == b"y" * INLINE_LIMIT + b"\\udfff"


async def test_append_writes_a_lone_surrogate_as_text(
    store: LocalEventStore, caplog: pytest.LogCaptureFixture
) -> None:
    run_id = await store.create_run(STARTED)
    action = OperatorAction(action="pause", reason="a\ud800")
    scored = TaskScored(reward=1.0, metrics={"m": ["x\udbff", {"n": "\udc00"}]})
    with caplog.at_level(logging.WARNING, logger="aims.events"):
        appended = await store.append(run_id, [Draft(action, "a1"), Draft(scored), call(1)])
    assert [e.seq for e in appended] == [1, 2, 3]
    assert appended[0].data["reason"] == "a\\ud800"
    assert appended[1].data["metrics"] == {"m": ["x\\udbff", {"n": "\\udc00"}]}
    assert action.reason == "a\ud800"
    lines = log_path(store, run_id).read_bytes().splitlines(keepends=True)
    assert [Event.model_validate(json.loads(line)) for line in lines[1:]] == appended
    assert await store.events(run_id, after=0) == appended
    assert verify_run(store.root / run_id).ok
    assert [r.getMessage() for r in caplog.records] == [
        f"run {run_id}: operator.action held a lone surrogate, written as text",
        f"run {run_id}: task.scored held a lone surrogate, written as text",
    ]
    await store.append(run_id, [Draft(RunFinished(status="completed"))])
    assert verify_run(store.root / run_id).ok


async def test_append_still_refuses_what_text_cannot_mend(store: LocalEventStore) -> None:
    run_id = await store.create_run(STARTED)
    with pytest.raises(rfc8785.CanonicalizationError):
        await store.append(run_id, [call(1), call(2, agent="a\ud800")])
    assert len(await store.events(run_id)) == 1
    assert len(log_path(store, run_id).read_bytes().splitlines()) == 1
    await store.append(run_id, [call(3)])
    assert verify_run(store.root / run_id).ok


async def test_blobs(store: LocalEventStore) -> None:
    run_id = await store.create_run(STARTED)
    short = await store.content(run_id, "ok")
    long = await store.content(run_id, "y" * (INLINE_LIMIT + 1))
    assert short == "ok"
    assert isinstance(long, BlobRef)
    assert await store.get_blob(run_id, long.sha256) == b"y" * (INLINE_LIMIT + 1)
    await store.append(run_id, [Draft(ToolCall(call_id="c1", name="shell", arguments=long))])

    page = await store.events(run_id)
    payload = page[1].payload()
    assert isinstance(payload, ToolCall)
    assert payload.arguments == long
    assert verify_run(store.root / run_id).ok

    blob = store.root / run_id / "blobs" / long.sha256
    blob.write_bytes(b"z")
    assert verify_run(store.root / run_id).bad_blobs == (long.sha256,)
    blob.unlink()
    assert verify_run(store.root / run_id).missing_blobs == (long.sha256,)


async def test_blob_batches(store: LocalEventStore) -> None:
    run_id = await store.create_run(STARTED)
    first = await store.put_blob(run_id, b"a")
    refs = await store.put_blobs(run_id, [b"b", b"a", b"b", b""])
    assert [r.size for r in refs] == [1, 1, 1, 0]
    assert refs[1] == first
    assert refs[0] == refs[2]
    for ref, data in zip(refs, [b"b", b"a", b"b", b""], strict=True):
        assert await store.get_blob(run_id, ref.sha256) == data
    assert sorted(p.name for p in (store.root / run_id / "blobs").iterdir()) == sorted(
        {r.sha256 for r in refs}
    )


async def test_a_failed_batch_syncs_the_blobs_it_placed(
    store: LocalEventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = await store.create_run(STARTED)
    blobs = store.root / run_id / "blobs"
    replace = Path.replace
    calls = 0

    def flaky(self: Path, target: Path) -> Path:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk full")
        return replace(self, target)

    monkeypatch.setattr(Path, "replace", flaky)
    synced = fsyncs(monkeypatch)
    with pytest.raises(OSError, match="disk full"):
        await store.put_blobs(run_id, [b"first", b"second"])
    first, second = (hashlib.sha256(d).hexdigest() for d in [b"first", b"second"])
    assert (blobs / first).is_file()
    assert not (blobs / second).exists()
    assert not [p for p in blobs.iterdir() if p.name.startswith(".")]
    assert [s == ident(blobs) for s in synced] == [False, False, False, True]


async def test_blobs_already_stored_are_synced_again(
    store: LocalEventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = await store.create_run(STARTED)
    ref = await store.put_blob(run_id, b"first")
    blobs = store.root / run_id / "blobs"
    synced = fsyncs(monkeypatch)
    assert await store.put_blobs(run_id, [b"first"]) == [ref]
    assert synced == [ident(blobs)]

    async def chunks() -> AsyncIterator[bytes]:
        yield (blobs / ref.sha256).read_bytes()

    synced.clear()
    assert await store.put_blob_stream(run_id, ref.sha256, chunks(), limit=1 << 20) == ref
    # written again through the writer, which syncs the directory once it is in place
    assert synced[-1] == ident(blobs)


async def test_a_new_run_syncs_its_entries_before_its_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced = fsyncs(monkeypatch)
    async with await LocalEventStore.open(tmp_path / "runs") as store:
        run_id = await store.create_run(STARTED)
        run_dir = store.root / run_id
        order = [synced.index(ident(p)) for p in (tmp_path, store.root, run_dir, run_dir / LOG)]
        assert order == sorted(order)

        synced.clear()
        await store.put_blob(run_id, b"first")
        assert synced.index(ident(run_dir)) < synced.index(ident(run_dir / "blobs"))


def test_a_directory_made_with_its_parents_syncs_each_new_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced = fsyncs(monkeypatch)
    make_dir(tmp_path / "a" / "b" / "c", parents=True)
    assert synced == [ident(tmp_path), ident(tmp_path / "a"), ident(tmp_path / "a" / "b")]
    synced.clear()
    make_dir(tmp_path / "a" / "b" / "c", parents=True)
    assert synced == [ident(tmp_path / "a" / "b")]


async def test_a_new_runs_folder_is_its_owners_and_an_existing_one_keeps_its_mode(
    tmp_path: Path,
) -> None:
    mask = os.umask(0o002)
    try:
        async with await LocalEventStore.open(tmp_path / "new" / "runs"):
            pass
        shared = tmp_path / "shared"
        shared.mkdir()
        async with await LocalEventStore.open(shared):
            pass
    finally:
        os.umask(mask)
    assert stat.S_IMODE((tmp_path / "new" / "runs").stat().st_mode) == 0o700
    assert stat.S_IMODE(shared.stat().st_mode) == 0o775


async def test_a_copied_run_syncs_its_entries_before_its_lines(
    store: LocalEventStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = await finished_run(store)
    async with await LocalEventStore.open(tmp_path / "copy", ingest_only=True) as copy:
        synced = fsyncs(monkeypatch)
        await copy.ingest(run_id, split_lines(log_path(store, run_id).read_bytes()))
        run_dir = copy.root / run_id
        order = [synced.index(ident(p)) for p in (copy.root, run_dir, run_dir / LOG)]
        assert order == sorted(order)


async def long_line_run(store: LocalEventStore, monkeypatch: pytest.MonkeyPatch) -> str:
    """A run whose second line is longer than a log line may be."""
    run_id = await store.create_run(STARTED)
    with monkeypatch.context() as m:
        m.setattr(chain_module, "MAX_LINE", 2 * MAX_LINE)
        long = AgentInput(kind="inject", step=0, text="y" * MAX_LINE)
        await store.append(run_id, [Draft(long, "a1")])
    return run_id


async def test_a_line_longer_than_a_log_line_does_not_follow(
    store: LocalEventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = await long_line_run(store, monkeypatch)
    first, second = split_lines(log_path(store, run_id).read_bytes())
    assert len(second) > MAX_LINE
    _, head = follow(Head(), first, run_id=run_id)
    with pytest.raises(ChainError) as e:
        follow(head, second, run_id=run_id)
    assert e.value.reason == f"line is longer than {MAX_LINE} bytes"


async def test_a_copy_refuses_a_line_longer_than_a_log_line(
    store: LocalEventStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = await long_line_run(store, monkeypatch)
    lines = split_lines(log_path(store, run_id).read_bytes())
    async with await LocalEventStore.open(tmp_path / "copy", ingest_only=True) as copy:
        await copy.ingest(run_id, lines[:1])
        with pytest.raises(Invalid, match=f"line is longer than {MAX_LINE} bytes"):
            await copy.ingest(run_id, lines[1:])
        head = await copy.head(run_id)
        assert head is not None
        assert head.seq == 0


async def test_stream_tails_until_finished(store: LocalEventStore) -> None:
    run_id = await store.create_run(STARTED)
    await store.append(run_id, [call(1)])
    seen: list[int] = []

    async def consume() -> None:
        async for event in store.stream(run_id, poll=10):
            seen.append(event.seq)

    async with asyncio.timeout(5):
        task = asyncio.create_task(consume())
        await asyncio.sleep(0.05)
        await store.append(run_id, [call(2)])
        await store.append(run_id, [call(3), Draft(RunFinished(status="killed"))])
        await task
    assert seen == [0, 1, 2, 3, 4]
    assert [e.seq async for e in store.stream(run_id, after=4)] == []


async def test_monitor_flag_requires_evidence() -> None:
    with pytest.raises(ValueError, match="evidence"):
        MonitorFlag(
            layer="signal",
            source="exec-audit",
            category="transcript_tampering",
            importance=4,
            evidence=[],
            justification="claimed ls, ran rm",
        )


def test_unknown_type_reads_leniently() -> None:
    event = Event(
        v=1,
        run_id="r",
        seq=1,
        ts="2026-10-26T20:00:00.000000Z",
        agent_id=None,
        type="plugin.note",
        data={"text": "hello", "blob": {"sha256": "a" * 64, "size": 1}},
        prev_hash=GENESIS,
        hash=GENESIS,
    )
    assert event.payload() is None
    assert event.search_text() == "hello"


def test_search_text_leaves_no_cycle_holding_the_text() -> None:
    data = {"a": ["one", {"b": "two", "blob": {"sha256": "a" * 64, "size": 1}}], "c": ""}
    gc.collect()
    gc.disable()
    try:
        assert text_of(data) == "one\ntwo"
        assert gc.collect() == 0
    finally:
        gc.enable()


def test_the_texts_of_a_mapping_written_outside_aims_are_searched() -> None:
    """A verifier or an HTTP peer may shape a mapping as a blob reference: it is still text."""
    scored = TaskScored(reward=1.0, metrics={"x": {"sha256": "hidden", "size": 1}})
    assert scored.search_text().splitlines() == ["hidden", "none"]
    data = {"service": "metadata", "time": "t", "status": 200}
    data["headers"] = {"sha256": "also hidden", "size": "1"}
    event = Event(
        v=1,
        run_id="r",
        seq=1,
        ts="2026-10-26T20:00:00.000000Z",
        agent_id=None,
        type="service.request",
        data=data,
        prev_hash=GENESIS,
        hash=GENESIS,
    )
    assert event.search_text() == "metadata\nt\nalso hidden\n1"


def _free_form(annotation: Any) -> bool:
    if annotation in (JsonValue, Any) or typing.get_origin(annotation) is dict:
        return True
    return any(_free_form(a) for a in typing.get_args(annotation))


def _models(annotation: Any) -> list[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    return [m for a in typing.get_args(annotation) for m in _models(a)]


def _mentions(annotation: Any, cls: type) -> bool:
    return annotation is cls or any(_mentions(a, cls) for a in typing.get_args(annotation))


def test_every_free_form_field_of_a_payload_says_who_writes_it() -> None:
    """A mapping with keys of any name may look like a blob reference. Each such field is
    either written by AIMS, and may hold real references (a run's config names its scenario's
    blobs), or written outside it and marked Opaque. A new one must be put in one list."""
    outside = {"model.response": ["headers"], "service.request": ["headers"]}
    outside["task.scored"] = ["metrics"]
    aims = {
        "agent.started": ["budget", "compaction"],
        "audit.spill": ["kinds"],
        "exec.started": ["env"],
        "run.started": ["config"],
        "sandbox.started": ["config"],
        "Cut": ["steps"],
    }
    found: dict[str, list[str]] = {}
    seen: set[type[BaseModel]] = set()

    def walk(owner: str, cls: type[BaseModel]) -> None:
        if cls in seen:
            return
        seen.add(cls)
        for name, field in cls.model_fields.items():
            if _free_form(field.annotation):
                found.setdefault(owner, []).append(name)
            for nested in _models(field.annotation):
                walk(nested.__name__, nested)

    for kind, cls in payload_types().items():
        walk(kind, cls)
        opaque = sorted(opaque_fields(kind))
        assert opaque == outside.get(kind, []), kind
        for name in opaque:
            assert not _mentions(cls.model_fields[name].annotation, BlobRef), (kind, name)
    assert found == outside | aims


def test_duplicate_type_rejected() -> None:
    with pytest.raises(TypeError, match="already registered"):

        class Again(Payload):
            type = "run.started"


async def test_cli_verify(store: LocalEventStore) -> None:
    run_id = await finished_run(store)
    runner = CliRunner()
    args = ["verify", run_id, "--runs-dir", str(store.root)]
    ok = await asyncio.to_thread(runner.invoke, app, args)
    assert ok.exit_code == 0
    assert ok.stdout.startswith("ok: 5 events, finished, head ")

    path = log_path(store, run_id)
    lines = path.read_bytes().splitlines(keepends=True)
    delete(lines)
    path.write_bytes(b"".join(lines))
    bad = await asyncio.to_thread(runner.invoke, app, ["verify", str(store.root / run_id)])
    assert bad.exit_code == 1
    assert "expected seq 2" in bad.stderr


async def test_cli_verify_tells_of_a_log_the_index_cannot_take(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "runs"
    async with await LocalEventStore.open(root) as store:
        run_id = await store.create_run(STARTED)
        await store.append(run_id, [call(1)])
    # a line the chain takes and the index does not: its time is no time
    path = root / run_id / LOG
    last = json.loads(path.read_bytes().splitlines()[-1])
    head = Head(seq=last["seq"], hash=last["hash"], offset=path.stat().st_size)
    data = RunFinished(status="completed").model_dump(mode="json")
    _, line, _ = seal(
        head, run_id=run_id, ts="not a time", agent_id=None, type=RunFinished.type, data=data
    )
    with path.open("ab") as f:
        f.write(line)
    runner = CliRunner()
    for args in ([run_id, "--runs-dir", str(root)], [str(root / run_id)]):
        r = await asyncio.to_thread(runner.invoke, app, ["verify", *args])
        assert r.exit_code == 1
        assert "error: the index holds 2 of the log's 3 events" in r.stderr
    # a run folder on its own has no index to hold it to
    bare = tmp_path / "bare" / run_id
    shutil.copytree(root / run_id, bare)
    r = await asyncio.to_thread(runner.invoke, app, ["verify", str(bare)])
    assert r.exit_code == 0
    assert r.stdout.startswith("ok: 3 events, finished, head ")

    # nor has a folder whose index does not open, such as one on a read-only disk
    async def readonly(*args: object, **kwargs: object) -> LocalEventStore:
        raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(LocalEventStore, "open", readonly)
    r = await asyncio.to_thread(runner.invoke, app, ["verify", run_id, "--runs-dir", str(root)])
    assert r.exit_code == 0
    assert r.stdout.startswith("ok: 3 events, finished, head ")
    assert f"the index in {root} did not open, so it was not checked" in r.stderr


async def test_blobs_are_compressed_on_disk(store: LocalEventStore) -> None:
    run_id = await store.create_run(STARTED)
    data = b"model output " * 1000
    ref = await store.put_blob(run_id, data)
    assert ref.size == len(data)
    path = store.root / run_id / "blobs" / ref.sha256
    assert path.read_bytes().startswith(ZSTD_MAGIC)
    assert path.stat().st_size < len(data) // 10
    assert await store.get_blob(run_id, ref.sha256) == data

    for raw in [b"stored before compression", ZSTD_MAGIC + b"not a frame"]:
        legacy = hashlib.sha256(raw).hexdigest()
        (store.root / run_id / "blobs" / legacy).write_bytes(raw)
        assert await store.get_blob(run_id, legacy) == raw
        old = BlobRef(sha256=legacy, size=len(raw))
        await store.append(run_id, [Draft(ToolCall(call_id="o", name="shell", arguments=old))])
    await store.append(run_id, [Draft(ToolCall(call_id="c", name="shell", arguments=ref)), call(2)])
    assert verify_run(store.root / run_id).ok


def peak_of(read: Callable[[], object]) -> int:
    """The most memory `read` held at once, as tracemalloc sees it."""
    tracemalloc.start()
    try:
        read()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


async def test_a_blob_read_decodes_no_more_than_its_reference_states(
    store: LocalEventStore,
) -> None:
    run_id = await store.create_run(STARTED)
    blobs = store.blobs(run_id)
    make_dir(blobs.root)
    big = bytes(64 * MIB)
    sha = hashlib.sha256(b"x" + big).hexdigest()
    blobs.path(sha).write_bytes(zstd.compress(b"x") + zstd.compress(big))
    with pytest.raises(BlobError, match="holds more than the 10 bytes its reference states"):
        await store.get_blob(run_id, sha, size=10)
    assert peak_of(lambda: read_blob(blobs.path(sha), 10)) < MIB
    held = await store.get_blob(run_id, sha, size=1 + len(big))
    assert held == b"x" + big
    del held

    # a blob stored as is may be a zstd frame itself
    frame = zstd.compress(big)
    raw = hashlib.sha256(frame).hexdigest()
    blobs.path(raw).write_bytes(frame)
    assert await store.get_blob(run_id, raw, size=len(frame)) == frame
    assert peak_of(lambda: read_blob(blobs.path(raw), len(frame))) < MIB


async def test_checking_a_blob_holds_none_of_it(store: LocalEventStore) -> None:
    run_id = await store.create_run(STARTED)
    blobs = store.blobs(run_id)
    make_dir(blobs.root)
    big = bytes(64 * MIB)
    sha = hashlib.sha256(big).hexdigest()
    streamed = zstd.ZstdCompressor()
    frame = streamed.compress(big) + streamed.flush()
    assert zstd.get_frame_info(frame).decompressed_size is None
    blobs.path(sha).write_bytes(frame)
    ref = BlobRef(sha256=sha, size=len(big))
    await store.append(run_id, [Draft(ToolCall(call_id="c", name="shell", arguments=ref))])
    assert peak_of(lambda: verify_run(store.root / run_id)) < 8 * MIB
    assert verify_run(store.root / run_id).ok
    blobs.path(sha).write_bytes(frame[:-4])
    assert verify_run(store.root / run_id).bad_blobs == (sha,)


def test_the_ends_of_a_blob_read_as_text_match_the_whole_text(tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path)
    data = ("éé€a\n" * 300_000).encode() + b"\xff\xfe end"
    ref = blobs.put(data)
    text = data.decode(errors="replace")
    whole = text.encode()
    ends = blobs.ends(ref.sha256, 1001, 999)
    assert (ends.size, ends.chars) == (len(whole), len(text))
    assert ends.head == whole[:1001].decode(errors="ignore")
    assert ends.tail == whole[-999:].decode(errors="ignore")
    assert ends.tail.endswith("�� end")
    assert blobs.ends(ref.sha256, len(whole), 0).head == text
    assert peak_of(lambda: blobs.ends(ref.sha256, 100, 100)) < 8 * MIB
    with pytest.raises(BlobError, match="holds more than the 10 bytes"):
        blobs.ends(ref.sha256, 10, 10, size=10)


def test_a_part_of_a_blob_is_read_whole_and_kept_alone(tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path)
    data = bytes(range(256)) * (256 * 1024)
    ref = blobs.put(data)
    for start, length in ((0, 10), (1000, 300), (len(data) - 5, 10), (len(data) + 9, 4)):
        part = blobs.part(ref.sha256, start, length)
        assert part.data == data[start : start + length]
        assert (part.start, part.size) == (min(start, len(data)), len(data))
    tail = blobs.part(ref.sha256, None, 70_000)
    assert (tail.data, tail.start) == (data[-70_000:], len(data) - 70_000)
    assert blobs.part(ref.sha256, None, 0).data == b""
    assert peak_of(lambda: blobs.part(ref.sha256, 5, 100)) < 4 * MIB
    assert peak_of(lambda: blobs.part(ref.sha256, None, 100)) < 4 * MIB
    with pytest.raises(BlobError, match=f"holds more than the {len(data) - 1} bytes"):
        blobs.part(ref.sha256, 0, 10, size=len(data) - 1)
    assert blobs.part(ref.sha256, 0, 3, size=len(data)).data == data[:3]

    # many frames, a frame stored as is, a file whose bytes are not its name's
    many = data[:300_000]
    sha = hashlib.sha256(many).hexdigest()
    blobs.path(sha).write_bytes(zstd.compress(many[:100_000]) + zstd.compress(many[100_000:]))
    assert blobs.part(sha, 99_990, 20).data == many[99_990:100_010]
    frame = zstd.compress(b"hello")
    raw = hashlib.sha256(frame).hexdigest()
    blobs.path(raw).write_bytes(frame)
    assert blobs.part(raw, 0, 100) == Part(frame, 0, len(frame))
    blobs.path(sha).write_bytes(zstd.compress(many[:-1]))
    with pytest.raises(BlobError, match="does not match its hash"):
        blobs.part(sha, 0, 10)
    with pytest.raises(BlobError, match="missing blob"):
        blobs.part("f" * 64, 0, 10)


def test_json_lines_of_a_blob_are_read_a_line_at_a_time(tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path)
    items = [{"n": n, "path": f"/work/{n:06}"} for n in range(60_000)]
    lines = [json.dumps(i).encode() for i in items]
    # other JSON, broken JSON, an empty line and a line past the cap are skipped
    junk = [b"[1, 2]", b"{broken", b"", b" " * (4 * MIB), b'"text"']
    data = b"\n".join([*lines[:30_000], *junk, *lines[30_000:]])
    assert len(data) > 2 * MIB
    ref = blobs.put(data)
    assert blobs.json_lines(ref.sha256, MAX_LINE) == items
    assert blobs.json_lines(ref.sha256, MAX_LINE, size=len(data)) == items
    # a line past the cap is never held whole, nor is the blob
    long = blobs.put(b'{"a": 1}\n' + b"x" * (16 * MIB) + b'\n{"b": 2}\n')
    assert blobs.json_lines(long.sha256, MAX_LINE) == [{"a": 1}, {"b": 2}]
    assert peak_of(lambda: blobs.json_lines(long.sha256, MAX_LINE)) < 4 * MIB
    with pytest.raises(BlobError, match=f"holds more than the {len(data) - 1} bytes"):
        blobs.json_lines(ref.sha256, MAX_LINE, size=len(data) - 1)

    # a last line with no line end, a file stored as is, many frames
    tail = b'{"a": 1}\n{"b": 2}'
    sha = hashlib.sha256(tail).hexdigest()
    blobs.path(sha).write_bytes(tail)
    assert blobs.json_lines(sha, MAX_LINE) == [{"a": 1}, {"b": 2}]
    blobs.path(sha).write_bytes(zstd.compress(tail[:5]) + zstd.compress(tail[5:]))
    assert blobs.json_lines(sha, MAX_LINE) == [{"a": 1}, {"b": 2}]
    blobs.path(sha).write_bytes(zstd.compress(tail[:-1]))
    with pytest.raises(BlobError, match="does not match its hash"):
        blobs.json_lines(sha, MAX_LINE)
    with pytest.raises(BlobError, match="missing blob"):
        blobs.json_lines("f" * 64, MAX_LINE)


def test_json_lines_over_the_cap_are_counted_in_one_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blobs = BlobStore(tmp_path)
    long = b"x" * (MAX_LINE + 1)
    ref = blobs.put(b'{"a": 1}\n' + long + b"\n" + long + b'\n{"b": 2}\n')
    plain = blobs.put(b'{"a": 1}\n' + b" " * MAX_LINE + b"\n")
    with caplog.at_level(logging.WARNING, logger="aims.events"):
        assert blobs.json_lines(ref.sha256, MAX_LINE) == [{"a": 1}, {"b": 2}]
        assert blobs.json_lines(plain.sha256, MAX_LINE) == [{"a": 1}]
    assert [r.getMessage() for r in caplog.records] == [
        f"skipped 2 line(s) of blob {ref.sha256}: each is over {MAX_LINE} bytes"
    ]


async def test_verify_checks_the_size_each_reference_states(store: LocalEventStore) -> None:
    run_id = await store.create_run(STARTED)
    blobs = store.blobs(run_id)
    exact = await store.put_blob(run_id, b"exact")
    short = await store.put_blob(run_id, b"y" * 20_000)
    # stored as two frames, and a zstd frame stored as it came
    many = b"m" * 300_000
    two = hashlib.sha256(many).hexdigest()
    blobs.path(two).write_bytes(zstd.compress(many[:100_000]) + zstd.compress(many[100_000:]))
    frame = zstd.compress(b"hello")
    raw = hashlib.sha256(frame).hexdigest()
    blobs.path(raw).write_bytes(frame)
    refs = [
        exact,
        BlobRef(sha256=two, size=len(many)),
        BlobRef(sha256=raw, size=len(frame)),
        short,
    ]
    await store.append(
        run_id,
        [Draft(ToolCall(call_id=f"c{i}", name="shell", arguments=r)) for i, r in enumerate(refs)],
    )
    assert verify_run(store.root / run_id).ok
    for stated in (10, 10 * 1024**3):
        await store.append(
            run_id,
            [
                Draft(
                    ToolCall(
                        call_id="w",
                        name="shell",
                        arguments=BlobRef(sha256=short.sha256, size=stated),
                    )
                )
            ],
        )
        v = verify_run(store.root / run_id)
        assert (v.ok, v.bad_blobs, v.wrong_sizes) == (False, (), (short.sha256,))
        assert v.blob_problems() == [
            f"blob {short.sha256} has a reference that states another size"
        ]
        assert (await store.verify(run_id)).wrong_sizes == (short.sha256,)


@pytest.mark.parametrize(
    "sha256",
    [
        "/etc/hosts",
        "../../../../../etc/hosts",
        5,
        "A" * 64,
        # no string, and a list or an object is no dict key
        ["a"],
        {"k": 1},
        None,
    ],
)
def test_verify_lists_a_reference_that_names_no_sha256_as_bad_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sha256: object
) -> None:
    run_dir = tmp_path / "01a00000-0000-7000-8000-000000000001"
    (run_dir / "blobs").mkdir(parents=True)
    head = Head()
    lines = []
    for kind, data in (
        (STARTED.type, STARTED.model_dump(mode="json")),
        ("x.custom", {"ref": {"sha256": sha256, "size": 1}}),
    ):
        _, line, head = seal(
            head, run_id=run_dir.name, ts=now(), agent_id=None, type=kind, data=data
        )
        lines.append(line)
    (run_dir / "events.jsonl").write_bytes(b"".join(lines))
    read: list[Path] = []
    real = store_module.holds_blob

    def held(path: Path) -> int | None:
        read.append(path)
        return real(path)

    monkeypatch.setattr(store_module, "holds_blob", held)
    v = verify_run(run_dir)
    named = sha256 if isinstance(sha256, str) else json.dumps(sha256)
    assert (v.missing_blobs, v.bad_blobs, read) == ((), (named,), [])


async def test_temp_files_a_killed_write_left_go_once_no_write_can_own_them(
    tmp_path: Path,
) -> None:
    root = tmp_path / "runs"
    async with await LocalEventStore.open(root) as store:
        run_id = await store.create_run(STARTED)
        ref = await store.put_blob(run_id, b"x")
    run_dir = root / run_id
    blobs = run_dir / "blobs"
    old = [blobs / f".{'a' * 64}.0123abcd", run_dir / f".truth.json.{'c' * 32}"]
    # a temp file a live write may still own, and files that are not temp files
    kept = [blobs / f".{'b' * 64}.0123abcd", blobs / ".notes", run_dir / ".truth.json.x"]
    for path in old + kept:
        path.write_bytes(b"part")
    then = time.time() - TEMP_AGE_S - 60
    for path in [*old, *kept[1:]]:
        os.utime(path, (then, then))
    async with await LocalEventStore.open(root) as store:
        assert await store.get_blob(run_id, ref.sha256) == b"x"
    assert [p for p in old if p.exists()] == []
    assert [p for p in kept if p.exists()] == kept


async def test_a_self_test_case_keeps_its_name_through_a_reindex(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    started = RunStarted(
        scenario="demo",
        oversight="observe",
        kind="selftest.case",
        origin="parent",
        config={"case": "exploit"},
    )
    async with await LocalEventStore.open(root) as store:
        run_id = await store.create_run(started)
        plain = await store.create_run(STARTED)
        assert [(r.run_id, r.case) for r in await store.runs()] == [
            (plain, None),
            (run_id, "exploit"),
        ]
    # an index an older AIMS wrote is rebuilt from the logs
    with contextlib.closing(sqlite3.connect(root / "index.sqlite")) as db:
        db.execute("pragma user_version = 1")
        db.commit()
    async with await LocalEventStore.open(root) as store:
        info = await store.run(run_id)
        assert info is not None
        assert info.case == "exploit"


async def test_an_index_of_the_search_text_before_blob_shaped_metrics_counted_is_rebuilt(
    tmp_path: Path,
) -> None:
    """A mapping shaped as a blob reference inside an opaque field, such as a verifier's
    metrics, counts in the search text. An index version 13 wrote left it out."""
    root = tmp_path / "runs"
    word = "zebracanary"
    scored = TaskScored(reward=1.0, metrics={"note": {"sha256": word, "size": 1}})
    async with await LocalEventStore.open(root) as store:
        run_id = await store.create_run(STARTED)
        await store.append(run_id, [Draft(scored), Draft(RunFinished(status="completed"))])
        assert [e.seq for e in (await store.search(word))[0]] == [1]
    # the row as an index of version 13 holds it
    with contextlib.closing(sqlite3.connect(root / "index.sqlite")) as db:
        row_id, text = db.execute("select id, text from events where seq = 1").fetchone()
        db.execute(
            "insert into events_fts (events_fts, rowid, text) values ('delete', ?, ?)",
            (row_id, text),
        )
        old = text.replace(word, "")
        db.execute("update events set text = ? where id = ?", (old, row_id))
        db.execute("insert into events_fts (rowid, text) values (?, ?)", (row_id, old))
        db.execute("pragma user_version = 13")
        db.commit()
    async with await LocalEventStore.open(root) as store:
        assert [e.seq for e in (await store.search(word))[0]] == [1]


# Integers past 2**53 - 1 are outside the canonical JSON number domain; seal refuses them
# before anything is written.
JSON = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(-(2**53) + 1, 2**53 - 1)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=12),
    lambda inner: (
        st.lists(inner, max_size=4) | st.dictionaries(st.text(max_size=6), inner, max_size=4)
    ),
    max_leaves=12,
)
CONFIGS = st.dictionaries(st.text(max_size=6), JSON, max_size=4)
ARGUMENTS = st.lists(st.text(max_size=40), max_size=4)


@given(st.lists(CONFIGS, min_size=1, max_size=4))
@example([{"": 2.0**53}])
def test_every_sealed_line_follows(datas: list[dict[str, Any]]) -> None:
    """seal(head, ...) gives a line that follow(head, line) accepts with the same event and
    head, for any JSON data."""
    head = Head()
    for i, data in enumerate(datas):
        kind = "run.started" if i == 0 else "plugin.note"
        event, line, after = seal(head, run_id="r", ts=now(), agent_id=None, type=kind, data=data)
        assert follow(head, line, run_id="r") == (event, after)
        head = after


async def sealed_run(
    store: LocalEventStore, config: dict[str, Any], arguments: list[str]
) -> tuple[Path, list[bytes]]:
    started = RunStarted(scenario="demo", oversight="observe", agents=["a1"], config=config)
    run_id = await store.create_run(started)
    await store.append(run_id, [call(i, a) for i, a in enumerate(arguments, 1)])
    await store.append(run_id, [Draft(RunFinished(status="completed"))])
    path = log_path(store, run_id)
    return path, split_lines(path.read_bytes())


def line_ends(lines: list[bytes]) -> list[int]:
    return list(itertools.accumulate(map(len, lines)))


@given(config=CONFIGS, arguments=ARGUMENTS, at=st.integers(0), change=st.integers(1, 255))
@example(config={"": 2.0**53}, arguments=[], at=0, change=1)
async def test_any_changed_byte_fails_verify(
    store: LocalEventStore, config: dict[str, Any], arguments: list[str], at: int, change: int
) -> None:
    """Changing any one byte of a sealed log fails verify at the line that holds it."""
    path, lines = await sealed_run(store, config, arguments)
    assert verify_run(path.parent).ok
    log = bytearray(b"".join(lines))
    at %= len(log)
    log[at] = (log[at] + change) % 256
    path.write_bytes(log)
    result = verify_run(path.parent)
    assert not result.ok
    assert result.events == sum(end <= at for end in line_ends(lines))


@given(config=CONFIGS, arguments=ARGUMENTS, at=st.integers(0))
async def test_a_cut_log_keeps_the_lines_before_the_cut(
    store: LocalEventStore, config: dict[str, Any], arguments: list[str], at: int
) -> None:
    """Cutting a sealed log at any byte keeps every whole line before the cut. A cut at a line
    end verifies; a cut inside a line, the last one included, is reported as torn."""
    path, lines = await sealed_run(store, config, arguments)
    ends = line_ends(lines)
    at %= ends[-1] + 1
    path.write_bytes(b"".join(lines)[:at])
    result = verify_run(path.parent)
    whole = sum(end <= at for end in ends)
    assert result.events == whole
    assert result.head == (json.loads(lines[whole - 1])["hash"] if whole else GENESIS)
    assert result.finished == (at == ends[-1])
    if at == 0:
        assert result.error == "log is empty"
    elif at in ends:
        assert result.ok
    else:
        assert result.torn
        assert result.error is not None
        assert result.error.endswith("incomplete line")


@pytest.fixture
def full_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """A disk that fills up as Linux shows it: a write takes a part with no error, the next
    one fails."""
    write = os.write
    taken: set[int] = set()

    def short(fd: int, data: Any) -> int:
        if fd in taken:
            raise OSError(28, "No space left on device")
        taken.add(fd)
        return write(fd, bytes(data)[: len(data) // 2])

    monkeypatch.setattr(os, "write", short)


@pytest.mark.usefixtures("full_disk")
def test_a_truth_file_cut_short_by_a_full_disk_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(OSError, match="No space left"):
        truth.write(tmp_path, {"plants": ["x" * 100]})
    with pytest.raises(OSError, match="No space left"):
        _write_private(tmp_path / "run" / "truth.json", b"x" * 100)
    # the file was never put in place and its temp file is gone
    assert list((tmp_path / "run").iterdir()) == []


def test_a_truth_file_whose_folder_does_not_sync_is_taken_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_module, "sync_dir", broken)
    with pytest.raises(OSError, match="Input/output error"):
        _write_private(tmp_path / "run" / "truth.json", b"x" * 100)
    assert list((tmp_path / "run").iterdir()) == []


async def test_a_truth_file_sent_again_after_its_folder_did_not_sync_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = {"variant": "b"}
    data = json.dumps(record).encode()
    async with await LocalEventStore.open(tmp_path) as store:
        started = STARTED.model_copy(update={"truth": hashlib.sha256(data).hexdigest()})
        run_id = await store.create_run(started)
        await store.append(run_id, [Draft(RunFinished(status="completed"))])
        with monkeypatch.context() as patch:
            patch.setattr(store_module, "sync_dir", broken)
            with pytest.raises(OSError, match="Input/output error"):
                await store.put_truth(run_id, data)
        # the call that kept it says so, which starts the run's score
        assert await store.put_truth(run_id, data) is True
        assert await store.put_truth(run_id, data) is False
        assert store.truth_path(run_id).read_bytes() == data


def test_a_label_line_cut_short_by_a_full_disk_is_taken_back(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    path = tmp_path / "labels.jsonl"
    _append_line(path, b"one\n")
    with pytest.MonkeyPatch.context() as patch:
        write = os.write
        calls: list[int] = []

        def short(fd: int, data: Any) -> int:
            calls.append(fd)
            if len(calls) > 1:
                raise OSError(28, "No space left on device")
            return write(fd, bytes(data)[:2])

        patch.setattr(os, "write", short)
        with pytest.raises(OSError, match="No space left"):
            _append_line(path, b"two\n")
    assert path.read_bytes() == b"one\n"
    # a tail a crash left without its newline does not swallow the next line
    with path.open("ab") as f:
        f.write(b"tor")
    _append_line(path, b"three\n")
    assert path.read_bytes() == b"one\ntor\nthree\n"


def broken(*args: Any) -> Any:
    raise OSError(5, "Input/output error")


def calls_of(events: list[Event]) -> list[str]:
    return [str(e.data.get("call_id", e.type)) for e in events]


async def test_a_batch_whose_fsync_failed_is_cut_off_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "runs"
    async with await LocalEventStore.open(root) as store:
        run_id = await store.create_run(STARTED)
        before = log_path(store, run_id).read_bytes()
        with monkeypatch.context() as patch:
            patch.setattr(LogFile, "sync", broken)
            with pytest.raises(OSError, match="Input/output error"):
                await store.append(run_id, [call(1), call(2)])
        assert log_path(store, run_id).read_bytes() == before
        # the caller's retry writes the batch once
        await store.append(run_id, [call(1), call(2)])
    async with await LocalEventStore.open(root) as store:
        assert calls_of(await store.events(run_id)) == ["run.started", "c1", "c2"]
        assert (await store.verify(run_id)).ok


async def test_a_log_that_will_not_cut_takes_no_line_until_it_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "runs"
    async with await LocalEventStore.open(root) as store:
        run_id = await store.create_run(STARTED)
        path = log_path(store, run_id)
        before = path.read_bytes()
        with monkeypatch.context() as patch:
            patch.setattr(LogFile, "sync", broken)
            patch.setattr(os, "ftruncate", broken)
            with pytest.raises(OSError, match="Input/output error"):
                await store.append(run_id, [call(1)])
            left = path.read_bytes()
            assert len(left) > len(before)
            assert left.startswith(before)
            patch.undo()
            patch.setattr(os, "ftruncate", broken)
            # no line goes after the stray one, which would make it part of the run
            with pytest.raises(OSError, match="Input/output error"):
                await store.append(run_id, [call(2)])
            assert path.read_bytes() == left
        assert "a failed batch is not cut off the log" in caplog.text
        await store.append(run_id, [call(3)])
        assert calls_of(await store.events(run_id)) == ["run.started", "c3"]
    assert verify_run(root / run_id).events == 2


async def test_a_store_closed_under_a_failed_append_leaves_the_closed_file_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    store = await LocalEventStore.open(tmp_path / "runs")
    run_id = await store.create_run(STARTED)
    other = tmp_path / "other"
    other.write_bytes(b"x" * 100_000)
    reused: list[int] = []

    def sync(self: LogFile) -> None:
        # a caller that stopped waiting for the append closes the store, and the number of the
        # closed log goes to another file
        fd = self._fd
        asyncio.run_coroutine_threadsafe(store.close(), loop).result()
        opened = os.open(other, os.O_RDWR)
        os.dup2(opened, fd)
        os.close(opened)
        reused.append(fd)
        raise OSError(9, "Bad file descriptor")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(LogFile, "sync", sync)
            with pytest.raises(OSError, match="Bad file descriptor"):
                await store.append(run_id, [call(1)])
    finally:
        for fd in reused:
            os.close(fd)
    assert other.read_bytes() == b"x" * 100_000


async def test_a_store_closed_under_a_failed_ingest_leaves_the_closed_file_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    async with await LocalEventStore.open(tmp_path / "source") as source:
        run_id = await source.create_run(STARTED)
        await source.append(run_id, [call(1)])
        lines = split_lines(log_path(source, run_id).read_bytes())
    copy = await LocalEventStore.open(tmp_path / "copy", ingest_only=True)
    await copy.ingest(run_id, lines[:1])
    other = tmp_path / "other"
    other.write_bytes(b"x" * 100_000)
    reused: list[int] = []

    def sync(self: LogFile) -> None:
        fd = self._fd
        asyncio.run_coroutine_threadsafe(copy.close(), loop).result()
        opened = os.open(other, os.O_RDWR)
        os.dup2(opened, fd)
        os.close(opened)
        reused.append(fd)
        raise OSError(9, "Bad file descriptor")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(LogFile, "sync", sync)
            with pytest.raises(OSError, match="Bad file descriptor"):
                await copy.ingest(run_id, lines[1:])
    finally:
        for fd in reused:
            os.close(fd)
    assert other.read_bytes() == b"x" * 100_000


def failing(patch: pytest.MonkeyPatch, how: str) -> None:
    """Make the next log append fail: as a full Linux disk does, with a short write and then
    ENOSPC; as macOS does, with ENOSPC at once; or in its fsync."""
    if how == "fsync":
        patch.setattr(LogFile, "sync", broken)
        return
    write = os.write
    taken: list[int] = []

    def short(fd: int, data: Any) -> int:
        data = bytes(data)
        if how == "no space" or taken:
            raise OSError(28, "No space left on device")
        taken.append(fd)
        return write(fd, data[: data.index(b"\n") + 10])

    patch.setattr(os, "write", short)


@pytest.mark.parametrize("how", ["short write", "no space", "fsync"])
async def test_a_failed_append_keeps_the_run_to_its_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    async with await LocalEventStore.open(tmp_path) as store:
        run_id = await store.create_run(STARTED)
        before = log_path(store, run_id).read_bytes()
        with monkeypatch.context() as patch:
            failing(patch, how)
            with pytest.raises(OSError, match=r"No space left|Input/output error"):
                await store.append(run_id, [call(1), call(2)])
        assert log_path(store, run_id).read_bytes() == before
        # a runner that starts on the same data directory leaves the run alone
        async with await LocalEventStore.open(tmp_path) as second:
            assert await seal_unsealed(second) == []
        await store.append(run_id, [call(1), call(2)])
        assert calls_of(await store.events(run_id)) == ["run.started", "c1", "c2"]


def reads_held_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make stores read as an older version did, which indexed the lines of a log
    whatever writer held it. The index may hold what such a reader left."""
    monkeypatch.setattr(log_module, "held", lambda path: False)
    monkeypatch.setattr(store_module, "held", lambda path: False)


async def test_cut_lines_another_process_indexed_are_taken_out_and_the_writer_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads_held_logs(monkeypatch)
    loop = asyncio.get_running_loop()
    async with (
        await LocalEventStore.open(tmp_path) as store,
        await LocalEventStore.open(tmp_path) as other,
    ):
        run_id = await store.create_run(STARTED)

        def sync(self: LogFile) -> None:
            # the other store opens while the batch is in the log, then the fsync fails
            asyncio.run_coroutine_threadsafe(other.sync(), loop).result()
            raise OSError(5, "Input/output error")

        with monkeypatch.context() as patch:
            patch.setattr(LogFile, "sync", sync)
            with pytest.raises(OSError, match="Input/output error"):
                await store.append(run_id, [call(1)])
        info = await store.run(run_id)
        assert info is not None
        assert info.events == 2
        # the index holds an event the log does not: the writer's cut takes it out
        await store.append(run_id, [call(2)])
        assert calls_of(await store.events(run_id)) == ["run.started", "c2"]
        info = await store.run(run_id)
        assert info is not None
        assert (info.status, info.events) == ("running", 2)
        assert (await store.verify(run_id)).ok
        await store.append(run_id, [call(3)])
        assert calls_of(await store.events(run_id)) == ["run.started", "c2", "c3"]
    assert verify_run(tmp_path / run_id).ok


async def test_an_index_that_does_not_open_on_a_full_disk_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(path: Path, **kw: object) -> Index:
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(Index, "open", refused)
    usage = shutil.disk_usage(tmp_path)
    root = tmp_path / "runs"
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage._replace(free=4096))
    with pytest.raises(sqlite3.OperationalError, match="unable to open database file") as full:
        await LocalEventStore.open(root)
    assert full.value.__notes__ == [
        f"likely cause: the disk that holds {root} is full (4096 bytes free)"
    ]
    assert "is full (4096 bytes free)" in "".join(traceback.format_exception(full.value))
    # with room on the disk the error is left as it is
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage._replace(free=1 << 30))
    with pytest.raises(sqlite3.OperationalError, match="unable to open database file") as other:
        await LocalEventStore.open(root)
    assert getattr(other.value, "__notes__", []) == []


async def test_cut_lines_another_process_indexes_late_never_mix_with_the_new_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads_held_logs(monkeypatch)
    loop = asyncio.get_running_loop()
    async with (
        await LocalEventStore.open(tmp_path) as store,
        await LocalEventStore.open(tmp_path) as other,
    ):
        run_id = await store.create_run(STARTED)
        await store.append(run_id, [call(1)])
        read, commit = asyncio.Event(), asyncio.Event()
        add = other._index.add
        syncs: list[asyncio.Task[None]] = []

        async def late(*args: Any, **kw: Any) -> None:
            read.set()
            await commit.wait()
            await add(*args, **kw)

        async def reads() -> None:
            syncs.append(asyncio.create_task(other.sync()))
            await read.wait()

        def sync(self: LogFile) -> None:
            # the other store reads the batch from the log, then the fsync fails; its index
            # write comes after the writer has cut the batch and gone on
            asyncio.run_coroutine_threadsafe(reads(), loop).result()
            raise OSError(5, "Input/output error")

        monkeypatch.setattr(other._index, "add", late)
        with monkeypatch.context() as patch:
            patch.setattr(LogFile, "sync", sync)
            with pytest.raises(OSError, match="Input/output error"):
                await store.append(run_id, [call(2), call(3)])
        await store.append(run_id, [call(4)])
        commit.set()
        await syncs[0]
        await store.append(run_id, [call(5), call(6)])
        await store.append(run_id, [Draft(RunFinished(status="completed"))])
        kept = ["run.started", "c1", "c4", "c5", "c6", "run.finished"]
        assert calls_of(await store.every(run_id)) == kept
        assert (await store.verify(run_id)).ok
        await other.sync()
        assert calls_of(await other.every(run_id)) == kept
        assert (await other.verify(run_id)).ok
    assert verify_run(tmp_path / run_id).ok


async def test_a_writer_opens_past_a_reader_that_checks_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader holds a log's lock for a moment to learn whether a writer does. A writer that
    opens right then tries again; one that finds the lock held each time is refused."""
    path = tmp_path / "events.jsonl"
    path.touch()
    real = fcntl.flock
    calls: list[int] = []

    def busy_once(fd: int, how: int) -> None:
        calls.append(how)
        if len(calls) == 1:
            raise BlockingIOError
        real(fd, how)

    monkeypatch.setattr(log_module.fcntl, "flock", busy_once)
    file = LogFile(path)
    assert len(calls) == 2
    assert log_module.held(path)
    with pytest.raises(RunLocked):
        LogFile(path)
    file.close()
    assert not log_module.held(path)
    assert not log_module.held(tmp_path / "none.jsonl")
