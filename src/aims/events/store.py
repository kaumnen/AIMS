import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC
from functools import partial
from pathlib import Path
from typing import Any, Protocol, Self

from aims.aio import settle
from aims.events.blobs import (
    TEMP,
    BlobError,
    BlobStore,
    BlobWriter,
    Ends,
    Part,
    holds_blob,
)
from aims.events.chain import MAX_LINE, ChainError, Head, follow, seal
from aims.events.disk import make_dir, sweep, sync_dir, write_all
from aims.events.index import (
    MAX_PAGE,
    CallCost,
    ExecActivity,
    FlagInfo,
    Index,
    IndexDiverged,
    Label,
    LabelKind,
    ListedCalls,
    RunInfo,
    SampleWindow,
    Served,
    StepInfo,
    UnitRow,
)
from aims.events.index import VERSION as INDEX_VERSION
from aims.events.log import (
    LogFile,
    checkpoint_ok,
    held,
    read_events,
    read_lines,
    settled,
    tail_only,
)
from aims.events.payloads import LogTruncated, RunFinished, RunStarted
from aims.events.schema import (
    BlobRef,
    Content,
    Draft,
    Event,
    blob_refs,
    blob_sizes,
    is_sha256,
    now,
)
from aims.text import LONE, lone_at, scrub

log = logging.getLogger("aims.events")

LOG = "events.jsonl"
BLOBS = "blobs"
INDEX = "index.sqlite"
TRUTH = "truth.json"
LABELS = "labels.jsonl"
GRAVE = ".deleted."
# in the runs folder of a control plane, which only it writes
CONTROL_PLANE = "control-plane.txt"
INLINE_LIMIT = 8 * 1024
CHUNK = 1000
# the marks the lag of a run keeps of where `unindexed` read its log
MARKS = 256
# the times `logged_events` reads a run whose index head moved back
LOGGED_TRIES = 3
RETRY_S = 1.0
RETRY_MAX_S = 300.0
TEMP_AGE_S = 3600.0
LOW_SPACE = 1024 * 1024
# the name of the file truth.json is written to before it is put in place
TRUTH_TEMP = re.compile(rf"\.{re.escape(TRUTH)}\.[0-9a-f]{{32}}")


class RunCorrupt(Exception):
    pass


class IndexChanged(RuntimeError):
    """A read of several parts found the index changed under it each time, as while another
    process resets it or a run's rows are dropped. A later read sees it whole."""


class TruthRefused(ValueError):
    """A truth file the store will not keep: its run is unknown or not sealed, or its bytes do
    not hash to what run.started committed to."""

    def __init__(self, message: str, *, status: int) -> None:
        super().__init__(message)
        self.status = status


class IndexUnwritable(sqlite3.OperationalError):
    """The index did not open because the folder of runs, or the index in it, cannot be
    written. Every reader opens the index to write, since it is brought up to the logs first."""


class ControlPlaneRuns(Exception):
    """A store that may write runs did not open: the folder is a control plane's. A run
    another process seals or adds there would differ from what the runners ship."""


class IngestError(Exception):
    """A batch of log lines the store refused. `head` is where its copy of the run ends."""

    def __init__(self, message: str, head: Head) -> None:
        super().__init__(message)
        self.head = head


class Gap(IngestError):
    """The batch starts after the store's head."""


class Diverged(IngestError):
    """The batch holds an event at a seq the store has with another hash."""


class Invalid(IngestError):
    """A line is not the valid next event."""


class MissingBlobs(IngestError):
    def __init__(self, missing: list[str], head: Head) -> None:
        super().__init__(f"{len(missing)} referenced blob(s) are not stored", head)
        self.missing = missing


def split_lines(body: bytes) -> list[bytes]:
    """The lines of a log excerpt, each with its newline. A last line without one is kept as is,
    so the chain check reports it."""
    parts = body.split(b"\n")
    lines = [part + b"\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


@dataclass(frozen=True, slots=True)
class Verification:
    """`torn` says the only fault in the chain is a last line still being written."""

    run_id: str
    events: int
    head: str
    finished: bool
    error: str | None = None
    missing_blobs: tuple[str, ...] = ()
    bad_blobs: tuple[str, ...] = ()
    torn: bool = False
    wrong_sizes: tuple[str, ...] = ()
    """Blobs a reference names with a size other than their own."""

    @property
    def ok(self) -> bool:
        return (
            self.error is None
            and not self.missing_blobs
            and not self.bad_blobs
            and not self.wrong_sizes
        )

    def blob_problems(self) -> list[str]:
        """What is wrong with the run's blobs, in words."""
        return [
            *(f"missing blob {sha}" for sha in self.missing_blobs),
            *(f"blob {sha} does not match its hash" for sha in self.bad_blobs),
            *(f"blob {sha} has a reference that states another size" for sha in self.wrong_sizes),
        ]


class EventStore(Protocol):
    async def create_run(
        self, started: RunStarted, *, blobs: Sequence[bytes] = (), run_id: str | None = None
    ) -> str:
        """Start a run with `started` as its first event, under `run_id` when given. `blobs` are
        stored before it, so refs to them in `started` resolve from the start."""
        ...

    async def append(self, run_id: str, drafts: Sequence[Draft]) -> list[Event]: ...

    async def put_blob(self, run_id: str, data: bytes) -> BlobRef: ...

    async def put_blobs(self, run_id: str, datas: Sequence[bytes]) -> list[BlobRef]: ...

    async def get_blob(self, run_id: str, sha256: str, size: int | None = None) -> bytes: ...

    async def get_part(
        self, run_id: str, sha256: str, start: int | None, length: int, size: int | None = None
    ) -> Part: ...

    async def get_ends(
        self, run_id: str, sha256: str, head: int, tail: int, size: int | None = None
    ) -> Ends: ...

    async def get_json_lines(
        self, run_id: str, sha256: str, size: int | None = None
    ) -> list[dict[str, Any]]: ...

    async def content(self, run_id: str, text: str) -> Content: ...

    def stream(self, run_id: str, *, after: int = -1) -> AsyncIterator[Event]: ...

    def pages(
        self, run_id: str, *, limit: int = MAX_PAGE, types: Sequence[str] = ()
    ) -> AsyncIterator[list[Event]]:
        """Every event of a run, a page at a time; IndexChanged when the index changes under
        the read."""
        ...

    async def run(self, run_id: str) -> RunInfo | None: ...

    async def runs(
        self,
        *,
        limit: int = 50,
        before: str | None = None,
        kind: str | None = None,
        origin: str | None = None,
        severity: int | None = None,
        category: str | None = None,
    ) -> list[RunInfo]: ...

    async def events(
        self,
        run_id: str,
        *,
        after: int | None = None,
        before: int | None = None,
        limit: int = 100,
        types: Sequence[str] = (),
        agent_id: str | None = None,
        query: str | None = None,
    ) -> list[Event]: ...

    async def flags(
        self,
        run_id: str,
        *,
        after: int | None = None,
        limit: int = 100,
        layer: str | None = None,
        category: str | None = None,
        min_importance: int | None = None,
        status: Sequence[str] = (),
        agent_id: str | None = None,
        tainted: bool | None = None,
        since: int | None = None,
    ) -> list[FlagInfo]: ...

    async def samples(
        self,
        run_id: str,
        *,
        agent_id: str | None = None,
        ts_from: int | None = None,
        ts_to: int | None = None,
        after: int | None = None,
        limit: int = MAX_PAGE,
        by_seq: bool = False,
    ) -> list[SampleWindow]: ...

    async def verify(self, run_id: str) -> Verification: ...

    async def wait_indexed(self, run_id: str, seq: int) -> None: ...

    async def log_head(self, run_id: str) -> Head | None:
        """Where the synced part of a run's log ends, also past an index that is behind it."""
        ...

    async def unindexed(
        self,
        run_id: str,
        *,
        after: int = -1,
        before: int | None = None,
        types: Sequence[str] = (),
        agent_id: str | None = None,
        limit: int = MAX_PAGE,
    ) -> list[Event]:
        """The events a run's log holds past its index, filtered as `events` filters: none
        unless the index is behind the log."""
        ...

    async def logged_events(
        self,
        run_id: str,
        *,
        after: int = -1,
        before: int | None = None,
        limit: int = 100,
        types: Sequence[str] = (),
        agent_id: str | None = None,
    ) -> list[Event]:
        """A page of `events` with the events the log holds past an index behind it."""
        ...

    async def rebuild(self) -> None: ...

    async def close(self) -> None: ...


@dataclass(slots=True)
class _Writer:
    """`cut` says a batch failed since the last write: its lines may still be in the log past
    `head`, or in the index of a process that read them there. `truncated` is the record of
    an unfinished tail cut off the log when it was opened, which goes first in the next batch
    that is written."""

    file: LogFile
    head: Head
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = False
    cut: bool = False
    truncated: LogTruncated | None = None


class _Keyed:
    """One lock per key, kept only while it is held or waited for."""

    def __init__(self) -> None:
        self._locks: dict[str, tuple[asyncio.Lock, list[int]]] = {}

    @contextlib.asynccontextmanager
    async def __call__(self, key: str) -> AsyncGenerator[None]:
        lock, users = self._locks.setdefault(key, (asyncio.Lock(), [0]))
        users[0] += 1
        try:
            async with lock:
                yield
        finally:
            users[0] -= 1
            if not users[0]:
                del self._locks[key]


@dataclass(slots=True)
class _Lag:
    """A run whose index stopped short of its log: its failed tries in a row, the wait before
    the next one, the loop time it is due and the task that makes it. `retake` says a writer
    or sink here found the index holding events of the run its log does not: a catch-up drops
    the run's rows and indexes it again from its log, even once that handle closed. `marks`
    are heads in the synced part of the log past the index, by seq, that `unindexed` read
    there: the next read starts at the last one before what it asks for."""

    tries: int = 1
    wait: float = 0.0
    due: float = 0.0
    task: asyncio.Task[None] | None = None
    retake: bool = False
    marks: dict[int, Head] = field(default_factory=dict)


@dataclass(slots=True)
class _Sink:
    """Write handle on a run another process writes, whose lines arrive by `ingest`."""

    file: LogFile
    head: Head
    blobs: set[str] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = False


class LocalEventStore:
    """Run logs under `root/<run_id>/`, indexed in `root/index.sqlite`.

    One store instance is the only writer of a run: it holds a flock on the log while open.
    A run is written here by `append`, or copied here line by line from its writer by `ingest`.
    An `ingest_only` store never appends, so every copy it holds stays byte for byte the
    writer's.

    On Linux, once `append` or `ingest` returns, its lines, the run directory and log they sit
    in, and every blob they reference survive a crash or power loss, provided the blobs were
    stored before the lines were written. On macOS `os.fsync` does not flush the drive cache,
    so the same holds after a process crash or kernel panic but not after power loss.
    F_FULLFSYNC would flush it, at about 4 ms per append against 0.02 ms.
    """

    def __init__(self, root: Path, index: Index, *, ingest_only: bool = False) -> None:
        self.root = root
        self.ingest_only = ingest_only
        self._index = index
        self._writers: dict[str, _Writer] = {}
        self._sinks: dict[str, _Sink] = {}
        self._ingested: set[str] = set()
        self._signals: dict[str, asyncio.Event] = {}
        self._changed = asyncio.Event()
        self._opening = _Keyed()
        self.listeners: list[Callable[[str], None]] = []
        self._taps: dict[str, list[Callable[[Sequence[Event]], None]]] = {}
        self._lags: dict[str, _Lag] = {}
        self._truths = asyncio.Lock()
        self._sealed: dict[str, Head] = {}
        self._generation: int | None = None
        self._closed = False

    @classmethod
    async def open(
        cls,
        root: Path,
        *,
        ingest_only: bool = False,
        reads: bool = False,
        on_reindex: Callable[[int, bool], object] | None = None,
    ) -> LocalEventStore:
        """`reads` says the caller only reads runs. Only such a store, or one that only
        ingests, opens the runs folder of a control plane. When the open indexes the runs
        again, which can take minutes, `on_reindex` first gets how many and whether an
        upgrade is why. A `root` this makes can be entered by its owner only, since runs hold
        prompts, output and file contents."""

        async def before_reset(version: int) -> None:
            if on_reindex is not None and (runs := len(await asyncio.to_thread(_run_ids, root))):
                on_reindex(runs, 0 < version < INDEX_VERSION)

        await asyncio.to_thread(make_dir, root, parents=True, mode=0o700)
        if not (ingest_only or reads) and await asyncio.to_thread((root / CONTROL_PLANE).exists):
            raise ControlPlaneRuns(
                f"{root} is the runs folder of a control plane. Only the control plane writes"
                " there; use another folder"
            )
        try:
            index = await Index.open(root / INDEX, before_reset=before_reset)
        except sqlite3.Error as e:
            await asyncio.to_thread(_note_space, e, root)
            if isinstance(e, sqlite3.OperationalError) and not _writable(root):
                raise IndexUnwritable(
                    f"{root} cannot be written, and aims keeps its index of the runs there"
                    f" ({e}). Use a copy you can write, or change who may write the folder"
                ) from e
            raise
        store = cls(root, index, ingest_only=ingest_only)
        try:
            store._generation = await index.generation()
            await store._sweep()
            await store.sync()
        except BaseException:
            await store.close()
            raise
        return store

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        self._closed = True
        for run_id in list(self._lags):
            await self._drop_lag(run_id)
        for run_id, writer in self._writers.items():
            if writer.cut:
                # the next open would take in what a failed batch left in the log
                try:
                    writer.file.truncate(writer.head.offset)
                except OSError as e:
                    log.error("run %s: a failed batch may stay in the log: %s", run_id, e)
            _close(writer)
        self._writers.clear()
        for sink in self._sinks.values():
            _close(sink)
        self._sinks.clear()
        await self._index.close()

    async def create_run(
        self, started: RunStarted, *, blobs: Sequence[bytes] = (), run_id: str | None = None
    ) -> str:
        """Start a run, under `run_id` when given. Its directory may already hold blobs. A start
        that fails leaves no log, and no directory unless one was there. A cancel meanwhile
        waits for the start, then seals the run as cancelled, as the caller never learns of it
        and so cannot seal it."""
        if self.ingest_only:
            raise RuntimeError("this store only ingests runs")
        run_id = run_id or str(uuid.uuid7())
        try:
            await settle(self._start(run_id, started, blobs))
        except asyncio.CancelledError:
            if self._begun(run_id):
                cut = RunFinished(status="cancelled", reason="cancelled as the run started")
                await settle(self.append(run_id, [Draft(cut)]))
            raise
        return run_id

    async def _start(self, run_id: str, started: RunStarted, blobs: Sequence[bytes]) -> None:
        """Make the run's directory and log, and write `started` as its first event. One that
        fails before that event is in the log takes back the log, and the directory when it made
        it."""
        run_dir = self._dir(run_id)
        made = not run_dir.exists()
        make_dir(run_dir)
        path: Path | None = None
        try:
            if blobs:
                await self.put_blobs(run_id, blobs)
            self._log(run_id).touch(exist_ok=False)
            path = self._log(run_id)
            await self.append(run_id, [Draft(started)])
        except BaseException:
            if not self._begun(run_id):
                writer = self._writers.pop(run_id, None)
                if writer is not None:
                    _close(writer)
                try:
                    if made:
                        _clear(self._bury(run_id))
                    elif path is not None:
                        path.unlink(missing_ok=True)
                except OSError as e:
                    log.warning("run %s: what its failed start made stays: %s", run_id, e)
            raise

    def _begun(self, run_id: str) -> bool:
        """Whether the run's first event is in its log, written by this store."""
        writer = self._writers.get(run_id)
        return writer is not None and writer.head.seq >= 0

    def prepare_run(self, run_id: str) -> None:
        """Make the directory of a run that is still to start, so its blobs can land first."""
        make_dir(self._dir(run_id))

    async def head(self, run_id: str) -> Head | None:
        """Where the indexed part of a run's log ends."""
        indexed = await self._index.head(run_id)
        if indexed is None:
            await self._missed(run_id)
            return None
        head, status = indexed
        if status == "corrupt":
            raise RunCorrupt(f"run {run_id} is marked corrupt")
        return head

    async def log_head(self, run_id: str) -> Head | None:
        """Where the synced part of a run's log ends: the index head, or past it while the
        index is behind the log. With no writer or sink here the log is read under the lock
        that opens one for the run, so a writer opening meanwhile cannot add lines it has not
        synced yet. Lines of a log a writer in another process holds do not count: it may
        not have synced them. A sealed run's head is read once. None too for a run another
        process deleted while its index was behind here."""
        head = await self.head(run_id)
        if run_id not in self._lags:
            return head
        if not self.holds(run_id):
            await self._gone(run_id)
            return None
        if (sealed := self._sealed.get(run_id)) is not None:
            return sealed

        def read() -> Head:
            path = self._log(run_id)
            after = head or Head()
            while True:
                chunk, error = _take(path, run_id, after, CHUNK)
                if chunk:
                    if not settled(path, chunk[-1][1]):
                        return after
                    after = chunk[-1][1]
                if error is not None or len(chunk) < CHUNK:
                    return after

        try:
            async with self._still(run_id) as handle:
                if handle is not None:
                    # a write sets the handle's head before its fsync, and holds the lock
                    # past it
                    return handle.head
                found = await asyncio.to_thread(read)
        except FileNotFoundError:
            if self.holds(run_id):
                raise
            await self._gone(run_id)
            return None
        if found.finished:
            self._sealed[run_id] = found
        return found if found.seq >= 0 else head

    async def unindexed(
        self,
        run_id: str,
        *,
        after: int = -1,
        before: int | None = None,
        types: Sequence[str] = (),
        agent_id: str | None = None,
        limit: int = MAX_PAGE,
    ) -> list[Event]:
        """The events of a run that the synced part of its log holds past its index, in seq
        order: none unless the index is behind the log. Of those, up to `limit` after seq
        `after` and before seq `before`, of `types` and of `agent_id` when given. A reader that
        must not miss the newest events of a run adds them to what `events` gives, as
        `logged_events` does. The read ends early at a line that does not follow the index
        head, as while the run is indexed again.

        The read starts at the last mark of the run's lag at or before `after` and past the
        index head, so a run far behind is not read from its index head each time. A read
        marks the line at `after`, its last line and every CHUNK lines. A cancel stops it."""
        events, _ = await self._past_index(
            run_id, after=after, before=before, types=types, agent_id=agent_id, limit=limit
        )
        return events

    async def _past_index(
        self,
        run_id: str,
        *,
        after: int,
        before: int | None,
        types: Sequence[str],
        agent_id: str | None,
        limit: int,
    ) -> tuple[list[Event], Head]:
        """`unindexed`, with the index head the read of the log began at. That head is read
        first, also for a run that is not behind."""
        try:
            start = await self.head(run_id) or Head()
        except RunCorrupt:
            return [], Head()
        lag = self._lags.get(run_id)
        if lag is None:
            return [], start
        try:
            end = await self.log_head(run_id)
        except RunCorrupt:
            return [], start
        if end is None:
            return [], start
        last = end.seq if before is None else min(end.seq, before - 1)
        kinds = frozenset(types)
        stop = threading.Event()

        def read(begin: Head) -> tuple[list[Event], dict[int, Head], bool]:
            """The events after `begin`, the marks read on the way, and whether the line after
            `begin` did not follow it."""
            out: list[Event] = []
            marks: dict[int, Head] = {}
            if last <= max(after, begin.seq) or limit < 1:
                return out, marks, False
            events = read_events(self._log(run_id), run_id, begin)
            n = 0
            try:
                for body, head in events:
                    n += 1
                    if (
                        head.seq > after
                        and (not kinds or body["type"] in kinds)
                        and (agent_id is None or body["agent_id"] == agent_id)
                    ):
                        out.append(Event.model_validate(body))
                    done = head.seq >= last or len(out) >= limit
                    if done or head.seq == after or n % CHUNK == 0:
                        marks[head.seq] = head
                    if done or stop.is_set():
                        break
            except OSError, ChainError:
                return out, marks, n == 0
            finally:
                events.close()
            return out, marks, False

        near = [seq for seq in lag.marks if start.seq <= seq <= after]
        begin = lag.marks[max(near)] if near else start
        try:
            out, marks, stale = await asyncio.to_thread(read, begin)
            if stale and begin is not start:
                lag.marks.clear()
                out, marks, _ = await asyncio.to_thread(read, start)
        finally:
            stop.set()
        if self._lags.get(run_id) is lag:
            lag.marks.update(marks)
            for seq in sorted(lag.marks):
                if seq >= start.seq and len(lag.marks) <= MARKS:
                    break
                del lag.marks[seq]
        return out, start

    def holds(self, run_id: str) -> bool:
        """Whether the run has a directory here. A run that was deleted has none, whichever
        process deleted it. A directory that cannot be read for another reason counts as
        there."""
        try:
            return stat.S_ISDIR(os.stat(self._dir(run_id)).st_mode)
        except FileNotFoundError, NotADirectoryError:
            return False
        except OSError:
            return True

    def logged(self, run_id: str) -> bool:
        """Whether a run's log here starts with the run's first event: a run the index may not
        hold for a while, as when another process rebuilds it, or it is behind the log. False
        for a log with no whole first event, which no catch-up indexes, as a writer that died
        while it wrote that line leaves. False too for a name that is no run id."""
        try:
            with self._log(run_id).open("rb") as f:
                line = f.readline(MAX_LINE + 1)
            follow(Head(), line, run_id=run_id)
        except KeyError, OSError, ChainError:
            return False
        return True

    def _forget(self, run_id: str) -> None:
        """Drop what this store remembers of a run another process deleted."""
        self._caught_up(run_id)
        self._sealed.pop(run_id, None)

    async def _gone(self, run_id: str) -> None:
        """Forget a lagging run another process deleted, once no catch-up of it is under way,
        and take back the rows one left in the index."""
        async with self._still(run_id):
            if run_id in self._lags:
                with contextlib.suppress(RunCorrupt):
                    await self._index_log(run_id)
            else:
                self._sealed.pop(run_id, None)

    async def _take_back(self, run_id: str) -> None:
        """Remove the index rows of a run that has no directory. An empty grave goes first, so
        the next open ends a removal that is cut short."""
        grave = self.root / f"{GRAVE}{run_id}.{uuid.uuid4().hex[:8]}"

        def dig() -> None:
            grave.mkdir()
            sync_dir(self.root)

        await asyncio.to_thread(dig)
        await self._index.remove(run_id)
        await asyncio.to_thread(_clear, grave)

    @contextlib.asynccontextmanager
    async def _still(self, run_id: str) -> AsyncGenerator[_Writer | _Sink | None]:
        """Hold the run's log still in this process: under the lock of its writer or sink,
        which is given, or with none open under the lock that opens one, so that every line
        the log holds meanwhile is synced. Not for a caller that holds either lock."""
        while True:
            handle = self._writers.get(run_id) or self._sinks.get(run_id)
            if handle is None:
                async with self._opening(run_id):
                    if (self._writers.get(run_id) or self._sinks.get(run_id)) is None:
                        yield None
                        return
            else:
                async with handle.lock:
                    if not handle.closed:
                        yield handle
                        return
            await asyncio.sleep(0)

    async def wait_indexed(self, run_id: str, seq: int, *, poll: float = 0.5) -> None:
        """Wait until the run's index holds event `seq`, while it is behind the log. The index
        is read again every `poll` seconds too: a catch-up that got as far as `seq` and then
        failed tells of no change."""
        while True:
            changed = self.changed()
            indexed = await self._index.head(run_id)
            if (-1 if indexed is None else indexed[0].seq) >= seq:
                return
            if indexed is None:
                await self._missed(run_id)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(poll):
                    await changed.wait()

    async def remove(self, run_id: str) -> None:
        """Delete a sealed run's directory and its index rows. An ingest-only store also drops
        a copy whose last lines never came, unless an ingest is writing it.

        The directory is first renamed to a grave, a name no run has, so a crash at any later
        point leaves nothing that reads as the run; the next open finishes the delete. A run
        with no directory gets an empty grave, so its index rows go at that open too. A grave
        that will not go is logged and left for that open.

        The lock that opens the run's writer or sink is held throughout, so a run made again
        under the same id starts once the rows of the old one are gone."""
        sink = self._sinks.get(run_id)
        if run_id in self._writers or (
            sink is not None and (not self.ingest_only or sink.lock.locked())
        ):
            raise RuntimeError(f"run {run_id} is open for writing")
        if sink is not None:
            self._drop_sink(run_id, sink)
        if not self.ingest_only:
            info = await self._index.run(run_id)
            if info is not None and info.status == "running":
                raise RuntimeError(f"run {run_id} is not sealed")
        self._ingested.discard(run_id)
        self._sealed.pop(run_id, None)
        await self._drop_lag(run_id)
        async with self._opening(run_id):
            if run_id in self._writers or run_id in self._sinks:
                raise RuntimeError(f"run {run_id} is open for writing")
            grave = await asyncio.to_thread(self._bury, run_id)
            await self._index.remove(run_id)
            await asyncio.to_thread(_clear, grave)

    def _bury(self, run_id: str) -> Path:
        """Rename a run's directory to a new grave, durably. A run with no directory gets an
        empty one."""
        grave = self.root / f"{GRAVE}{run_id}.{uuid.uuid4().hex[:8]}"
        try:
            self._dir(run_id).rename(grave)
        except FileNotFoundError:
            grave.mkdir()
        sync_dir(self.root)
        return grave

    async def _sweep(self) -> None:
        """Finish the deletes a crash cut short: forget the index rows of each grave's run,
        unless the run was made again since, then delete the grave. Then delete the temp files
        that writes a kill cut short left."""

        def graves() -> list[tuple[Path, str | None]]:
            """Each grave with the run whose index rows go: None when the run is here again."""
            out: list[tuple[Path, str | None]] = []
            for path in sorted(self.root.iterdir()):
                if path.name.startswith(GRAVE):
                    run_id = path.name.removeprefix(GRAVE).rpartition(".")[0]
                    gone = is_run_id(run_id) and not (self.root / run_id).exists()
                    out.append((path, run_id if gone else None))
            return out

        for grave, run_id in await asyncio.to_thread(graves):
            if run_id is not None:
                try:
                    await self._index.remove(run_id)
                except Exception as e:
                    log.warning("%s stays until the next open: %s", grave, e)
                    continue
            await asyncio.to_thread(_clear, grave)
        await asyncio.to_thread(self._sweep_temps)

    def _sweep_temps(self) -> None:
        """Delete the temp files that truth and blob writes a kill cut short left in the runs.
        Only those last written TEMP_AGE_S ago or more go: a newer one may be the file of a
        write still going on, here or in another process, which would fail without it."""
        before = time.time() - TEMP_AGE_S
        for path in self.root.iterdir():
            if not is_run_id(path.name):
                continue
            try:
                gone = sweep(path, TRUTH_TEMP, before) + sweep(path / BLOBS, TEMP, before)
            except OSError as e:
                log.warning("%s: its temp files stay until the next open: %s", path, e)
                continue
            if gone:
                log.info("run %s: deleted %d temp files that stopped writes left", path.name, gone)

    def run_ids(self) -> list[str]:
        """Every run with a log here."""
        return self._run_ids()

    def tap(self, run_id: str, fn: Callable[[Sequence[Event]], None]) -> Callable[[], None]:
        """Call `fn` with each batch this store appends to `run_id`, in seq order, as soon as
        it is written and before `append` returns, whether or not the index took it. `fn` must
        not block. Returns a function that removes the tap."""
        taps = self._taps.setdefault(run_id, [])
        taps.append(fn)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                taps.remove(fn)
            if not taps and self._taps.get(run_id) is taps:
                del self._taps[run_id]

        return remove

    def changed(self) -> asyncio.Event:
        """Set once any run gets events after this call. Take it before reading, then wait."""
        return self._changed

    async def lines(
        self,
        run_id: str,
        head: Head,
        *,
        upto: int,
        max_events: int = CHUNK,
        max_bytes: int = 4 * 1024 * 1024,
    ) -> tuple[list[bytes], Head]:
        """The exact log lines after `head`, up to seq `upto`, as many as fit the caps, and the
        head after the last one."""

        def read() -> tuple[list[bytes], Head]:
            out: list[bytes] = []
            size = 0
            after = head
            if after.seq >= upto:
                return out, after
            for line, _, next_head in read_lines(self._log(run_id), run_id, head):
                if out and size + len(line) > max_bytes:
                    break
                out.append(line)
                size += len(line)
                after = next_head
                if after.seq >= upto or len(out) >= max_events:
                    break
            return out, after

        return await asyncio.to_thread(read)

    async def seek(self, run_id: str, seq: int) -> Head:
        """The verified head of a run's log after event `seq`, scanning from the start."""

        def find() -> Head:
            head = Head()
            if seq < 0:
                return head
            for _, after in read_events(self._log(run_id), run_id, Head()):
                head = after
                if head.seq >= seq:
                    return head
            raise KeyError(f"run {run_id} has no event {seq}")

        return await asyncio.to_thread(find)

    async def ingest(self, run_id: str, lines: Sequence[bytes]) -> Head:
        """Copy log lines written by another store. Lines this store already holds are checked
        by hash and skipped; the rest must continue the chain at its head, and every blob they
        reference must be stored first. Completes even if cancelled."""
        return await asyncio.shield(self._ingest(run_id, lines))

    async def _ingest(self, run_id: str, lines: Sequence[bytes]) -> Head:
        if run_id in self._writers:
            raise RuntimeError(f"run {run_id} is written here, not ingested")
        sink = await self._sink(run_id)
        async with sink.lock:
            if sink.closed:
                raise RuntimeError(f"ingest handle for run {run_id} was closed after an I/O error")
            head = sink.head
            if not lines:
                return head
            fresh = await self._overlap(run_id, head, lines)
            if not fresh:
                return head
            if head.finished:
                raise Invalid("the run is already finished", head)
            events, after, error = await asyncio.to_thread(_follow_all, head, fresh, run_id)
            if error is not None:
                raise error
            refs: set[str] = set()
            for e in events:
                for sha in blob_refs(e.type, e.data):
                    if not is_sha256(sha):
                        raise Invalid(f"event {e.seq} names a blob by no sha256", head)
                    refs.add(sha)
            refs -= sink.blobs
            if refs:
                missing = await asyncio.to_thread(self._blobs(run_id).missing, sorted(refs))
                sink.blobs.update(refs - set(missing))
                if missing:
                    raise MissingBlobs(missing, head)
            try:
                sink.file.write(b"".join(fresh))
                await asyncio.to_thread(sink.file.sync)
            except OSError:
                # a store close during the fsync closed the file, and its number may be
                # another file's by now
                if not sink.closed:
                    with contextlib.suppress(OSError):
                        sink.file.truncate(head.offset)
                self._drop_sink(run_id, sink)
                raise
            sink.head = after
            await self._keep_up(run_id, events, after)
            if after.finished:
                self._drop_sink(run_id, sink)
        self._notify(run_id)
        return after

    async def _overlap(self, run_id: str, head: Head, lines: Sequence[bytes]) -> list[bytes]:
        """The lines past `head`, once those at or before it match what is stored."""
        try:
            first = json.loads(lines[0])["seq"]
        except ValueError, KeyError, TypeError:
            raise Invalid("the first line is not an event", head) from None
        if not isinstance(first, int) or first < 0:
            raise Invalid("the first line has no seq", head)
        if first > head.seq + 1:
            raise Gap(f"the batch starts at seq {first}, this copy ends at {head.seq}", head)
        known = min(len(lines), head.seq + 1 - first)
        if known <= 0:
            return list(lines)
        claimed: dict[int, str] = {}
        for i, line in enumerate(lines[:known]):
            try:
                event = json.loads(line)
                seq, hash_ = event["seq"], event["hash"]
            except ValueError, KeyError, TypeError:
                raise Invalid(f"line {i} is not an event", head) from None
            if seq != first + i:
                raise Invalid(f"line {i} has seq {seq}, expected {first + i}", head)
            claimed[seq] = hash_
        stored = await self._hashes(run_id, first, first + known - 1)
        for seq, hash_ in claimed.items():
            if stored.get(seq) != hash_:
                raise Diverged(
                    f"event {seq} differs from the copy here (sent {str(hash_)[:16]},"
                    f" stored {str(stored.get(seq))[:16]})",
                    head,
                )
        return list(lines[known:])

    async def _sink(self, run_id: str) -> _Sink:
        async with self._opening(run_id):
            sink = self._sinks.get(run_id)
            if sink is not None:
                return sink
            run_dir = self._dir(run_id)
            await asyncio.to_thread(make_dir, run_dir)
            path = self._log(run_id)
            file = LogFile(path)
            try:
                head, refs, error = await asyncio.to_thread(scan, path, run_id)
                await self._index_log(run_id, mine=True)
                if error is not None:
                    if not await asyncio.to_thread(tail_only, path, error.offset):
                        raise RunCorrupt(f"run {run_id}: {error}")
                    dropped = await asyncio.to_thread(file.truncate, error.offset)
                    log.info("run %s: cut %d unfinished bytes off the copy", run_id, len(dropped))
            except BaseException:
                file.close()
                raise
            held = set(refs) - set(self._blobs(run_id).missing(sorted(refs)))
            sink = _Sink(file, head, held)
            self._sinks[run_id] = sink
            self._ingested.add(run_id)
            return sink

    def _drop_sink(self, run_id: str, sink: _Sink) -> None:
        _close(sink)
        if self._sinks.get(run_id) is sink:
            del self._sinks[run_id]

    async def append(self, run_id: str, drafts: Sequence[Draft]) -> list[Event]:
        """Chain, write, fsync and index `drafts` as one batch. Completes even if cancelled.
        Once the batch is in the log it is returned, even when the index failed to take it: the
        log is the record, and the index catches up from it. The first batch after an
        unfinished tail was cut off the log starts with the record of that cut, which the
        taps see and the call does not return."""
        if self.ingest_only:
            raise RuntimeError("this store only ingests runs")
        if not drafts:
            return []
        return await asyncio.shield(self._append(run_id, drafts))

    async def _append(self, run_id: str, drafts: Sequence[Draft]) -> list[Event]:
        writer = await self._writer(run_id)
        async with writer.lock:
            if writer.cut and not writer.closed:
                await self._cut(run_id, writer)
            if writer.closed:
                raise RuntimeError(f"writer for run {run_id} is closed")
            start = head = writer.head
            events: list[Event] = []
            lines: list[bytes] = []
            extra = writer.truncated is not None
            if writer.truncated is not None:
                drafts = [Draft(writer.truncated), *drafts]
            for draft in drafts:
                kind, data = draft.payload.type, draft.payload.model_dump(mode="json")
                chain = partial(
                    seal, head, run_id=run_id, ts=now(), agent_id=draft.agent_id, type=kind
                )
                try:
                    body, line, head = chain(data=data)
                except ValueError:
                    # canonical JSON refuses a lone surrogate; seal the same event with it as
                    # text, so the hash covers what is written. Any other error comes again.
                    body, line, head = chain(data=scrub(data))
                    log.warning("run %s: %s held a lone surrogate, written as text", run_id, kind)
                events.append(Event.model_validate(body))
                lines.append(line)
            try:
                writer.file.write(b"".join(lines))
                writer.head = head
                await asyncio.to_thread(writer.file.sync)
            except OSError:
                # lines of the batch may be in the log: the next open would take them in, and a
                # retry would write them twice. The writer cuts them off, now and before it
                # writes again, and keeps the log's lock: the run goes on in this process, and
                # no other one may take it over meanwhile. Not in a thread, where a store close
                # could close the file under the cut
                writer.head, writer.cut = start, True
                if not writer.closed:
                    try:
                        writer.file.truncate(start.offset)
                    except OSError as e:
                        log.error("run %s: a failed batch is not cut off the log: %s", run_id, e)
                raise
            writer.truncated = None
            await self._keep_up(run_id, events, head)
            if head.finished:
                self._discard(run_id, writer)
            for fn in list(self._taps.get(run_id, ())):
                try:
                    fn(events)
                except Exception:
                    log.exception("an append tap of run %s failed", run_id)
        self._notify(run_id)
        return events[extra:]

    async def _cut(self, run_id: str, writer: _Writer) -> None:
        """Cut the lines of a batch that failed off the open log of `writer`, before it writes
        again. When another process indexed them while they were there, the run is indexed
        again from its log. The cut is not run in a thread, where a store close could close the
        file under it."""
        writer.file.truncate(writer.head.offset)
        await self._index_log(run_id)
        writer.cut = False

    async def put_blob(self, run_id: str, data: bytes) -> BlobRef:
        return await asyncio.to_thread(self._blobs(run_id).put, data)

    async def put_blobs(self, run_id: str, datas: Sequence[bytes]) -> list[BlobRef]:
        return await asyncio.to_thread(self._blobs(run_id).put_many, datas)

    async def put_blob_stream(
        self, run_id: str, sha256: str, chunks: AsyncIterator[bytes], *, limit: int
    ) -> BlobRef:
        """Store a blob file sent as another store holds it, checked against `sha256`. One
        already stored is written again from what is sent, through the same caps: a good copy
        then takes the place of a file an older writer kept past the bound."""
        blobs = self._blobs(run_id)
        writer: BlobWriter = await asyncio.to_thread(blobs.writer, sha256, limit=limit)
        try:
            pending: list[bytes] = []
            size = 0
            async for chunk in chunks:
                pending.append(chunk)
                size += len(chunk)
                if size >= 1024 * 1024:
                    await asyncio.to_thread(writer.write, b"".join(pending))
                    pending, size = [], 0
            if pending:
                await asyncio.to_thread(writer.write, b"".join(pending))
            ref = await asyncio.to_thread(writer.commit)
        except BaseException:
            await asyncio.to_thread(writer.abort)
            raise
        sink = self._sinks.get(run_id)
        if sink is not None:
            sink.blobs.add(sha256)
        return ref

    async def missing_blobs(self, run_id: str, shas: Sequence[str]) -> list[str]:
        return await asyncio.to_thread(self._blobs(run_id).missing, shas)

    def blob_path(self, run_id: str, sha256: str) -> Path:
        """The file of a stored blob, as `put_blob` wrote it. KeyError if it is not stored."""
        path = self._blobs(run_id).path(sha256)
        if not path.is_file():
            raise KeyError(f"run {run_id} has no blob {sha256}")
        return path

    async def get_blob(self, run_id: str, sha256: str, size: int | None = None) -> bytes:
        """A blob's bytes. Pass the `size` its reference states: a blob that would decode past
        it raises BlobError."""
        return await asyncio.to_thread(self._blobs(run_id).get, sha256, size)

    async def get_part(
        self, run_id: str, sha256: str, start: int | None, length: int, size: int | None = None
    ) -> Part:
        """`length` bytes of a blob from `start`, its last ones when `start` is None. The read
        checks the whole blob and holds only the part."""
        return await asyncio.to_thread(self._blobs(run_id).part, sha256, start, length, size)

    async def get_ends(
        self, run_id: str, sha256: str, head: int, tail: int, size: int | None = None
    ) -> Ends:
        """A blob's text kept at its first `head` and last `tail` bytes, as `Ends` tells. The
        read checks the whole blob and holds only those."""
        return await asyncio.to_thread(self._blobs(run_id).ends, sha256, head, tail, size)

    async def get_json_lines(
        self, run_id: str, sha256: str, size: int | None = None
    ) -> list[dict[str, Any]]:
        """The JSON object on each line of a blob. The read takes a line at a time, skips other
        lines and any line longer than a log line may be, and checks the whole blob."""
        return await asyncio.to_thread(self._blobs(run_id).json_lines, sha256, MAX_LINE, size)

    async def content(self, run_id: str, text: str) -> Content:
        """Inline short text, store long text as a blob. A lone surrogate is written `\\ud800`."""
        text = scrub(text)
        data = text.encode()
        return text if len(data) <= INLINE_LIMIT else await self.put_blob(run_id, data)

    async def stream(
        self, run_id: str, *, after: int = -1, poll: float = 0.5
    ) -> AsyncIterator[Event]:
        """Events after `after`, then live ones as they land. Ends after `run.finished`. Only
        events up to the run's indexed head, each the one after the event before it: while the
        index lacks that one, as while a retake or a rebuild in another process indexes the run
        again, the stream waits, also while the index holds no run whose log is here. KeyError
        for a run with neither."""
        cursor = after
        while True:
            signal = self._signals.setdefault(run_id, asyncio.Event())
            indexed = await self._index.head(run_id)
            if indexed is None and not self.logged(run_id):
                raise KeyError(f"unknown run {run_id}")
            if indexed is None:
                await self._missed(run_id)
            head = Head() if indexed is None else indexed[0]
            if head.finished and cursor >= head.seq:
                return
            batch: list[Event] = []
            if head.seq > cursor:
                batch = await self._index.events(
                    run_id, after=cursor, before=head.seq + 1, limit=MAX_PAGE
                )
            for event in batch:
                if event.seq != cursor + 1:
                    break
                yield event
                cursor = event.seq
                if event.type == "run.finished":
                    return
            else:
                if batch:
                    continue
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(poll):
                    await signal.wait()

    async def _indexed(self, run_id: str, events: Sequence[Event], head: Head) -> None:
        """Index `events`; the batch that seals the run names its variant from its truth file
        in the same write. A review's first batch also notifies the run it reviews, whose
        `reviews` count just changed."""
        variant = None
        if head.finished and any(e.type == RunFinished.type for e in events):
            truth = await asyncio.to_thread(_read_truth, self._dir(run_id))
            variant = None if truth is None else _variant(truth)
        await self._index.add(events, head, variant=variant)
        first = events[0] if events else None
        if first is not None and first.seq == 0 and isinstance(o := first.data.get("origin"), str):
            for listener in self.listeners:
                listener(o)

    def truth_path(self, run_id: str) -> Path:
        return self._dir(run_id) / TRUTH

    async def put_truth(self, run_id: str, data: bytes) -> bool:
        """Keep the truth file of the sealed run `run_id`, outside its log and blobs, mode 0600,
        and name the run's variant from it. It must hash to the truth run.started committed to.
        Returns True from the one call that kept it, False when the same file was kept before.
        Raises TruthRefused.

        The variant is named before the file is written, so a call that fails leaves no file
        and the next one keeps it, names the variant and returns True."""
        async with self._truths:
            return await self._put_truth(run_id, data)

    async def _put_truth(self, run_id: str, data: bytes) -> bool:
        info = await self._index.run(run_id)
        if info is None:
            raise TruthRefused(f"no run {run_id}", status=404)
        if info.status == "running":
            raise TruthRefused(f"run {run_id} is not sealed yet", status=409)
        committed = (await self._first(run_id)).get("truth")
        digest = hashlib.sha256(data).hexdigest()
        if committed is None:
            raise TruthRefused(f"run {run_id} committed to no truth file", status=409)
        if digest != committed:
            raise TruthRefused(
                f"the truth file hashes to {digest}, run.started committed to {committed}",
                status=422,
            )
        try:
            truth = json.loads(data)
        except ValueError:
            raise TruthRefused("the truth file is not JSON", status=422) from None
        if not isinstance(truth, dict):
            raise TruthRefused("the truth file is not a JSON object", status=422)
        # the index cannot write one, so each try would fail the same way
        if lone_at(truth) is not None:
            raise TruthRefused(f"the truth file {LONE}", status=422)
        target = self.truth_path(run_id)
        variant = _variant(truth)
        if await asyncio.to_thread(_same_file, target, data):
            # a power cut can lose the index write that named it
            if info.variant != variant:
                await self._index.set_variant(run_id, variant)
            return False
        await self._index.set_variant(run_id, variant)
        await asyncio.to_thread(_write_private, target, data)
        return True

    async def _first(self, run_id: str) -> dict[str, Any]:
        """The data of a run's first event: from the index, or from the log when the index
        gives none, as while a drop takes the run's rows."""
        events = await self._index.events(run_id, limit=1)
        if events and events[0].seq == 0:
            return events[0].data

        def read() -> dict[str, Any]:
            with self._log(run_id).open("rb") as f:
                line = f.readline(MAX_LINE + 1)
            return follow(Head(), line, run_id=run_id)[0]["data"]

        return await asyncio.to_thread(read)

    async def add_label(
        self, run_id: str, flag: int, label: LabelKind, *, by: str, note: str = ""
    ) -> Label:
        """Label the flag at seq `flag` of run `run_id`, in the run's labels file beside its
        log, never in the log itself. Raises KeyError when there is no such flag."""
        events = await self._index.events(run_id, after=flag - 1, before=flag + 1, limit=1)
        if events and events[0].seq == flag:
            kind: str | None = events[0].type
        else:
            # the index may be behind the log, or emptied by a rebuild in another process
            kind = await self._logged_type(run_id, flag)
        if kind != "monitor.flag":
            raise KeyError(f"run {run_id} has no flag at seq {flag}")
        made = Label(run_id=run_id, flag=flag, label=label, note=note, by=by, at=now())
        line = made.model_dump_json().encode() + b"\n"
        await asyncio.to_thread(_append_line, self._dir(run_id) / LABELS, line)
        await self._index.put_labels([made])
        return made

    async def _logged_type(self, run_id: str, seq: int) -> str | None:
        """The type of event `seq` of a run the index did not give: read from the log past
        where the index ends, or asked of the index again when it ends past `seq`, since a
        rebuild may have filled it in since. None when there is no such event."""
        if not is_run_id(run_id):
            return None
        indexed = await self._index.head(run_id)
        start = Head() if indexed is None else indexed[0]
        if start.seq >= seq:
            events = await self._index.events(run_id, after=seq - 1, before=seq + 1, limit=1)
            return events[0].type if events and events[0].seq == seq else None

        def find() -> str | None:
            after = start
            while after.seq < seq:
                chunk, error = _take(self._log(run_id), run_id, after, CHUNK)
                for event, after in chunk:
                    if after.seq == seq:
                        return event["type"]
                if error is not None or len(chunk) < CHUNK:
                    return None
            return None

        try:
            async with self._still(run_id):
                return await asyncio.to_thread(find)
        except FileNotFoundError:
            return None

    async def merge_labels(self, run_id: str, labels: Sequence[Label]) -> int:
        """Keep the labels of `run_id` another store made that this one lacks; returns how
        many were new. Every label sent is indexed, so the sender's retry after an index write
        that failed indexes those the file took."""
        path = self._dir(run_id) / LABELS
        held = {(x.flag, x.at, x.by) for x in await asyncio.to_thread(_read_labels, path)}
        fresh = [x for x in labels if (x.flag, x.at, x.by) not in held]
        if fresh:
            data = b"".join(x.model_dump_json().encode() + b"\n" for x in fresh)
            await asyncio.to_thread(_append_line, path, data)
        await self._index.put_labels(labels)
        return len(fresh)

    def labels_path(self, run_id: str) -> Path:
        return self._dir(run_id) / LABELS

    async def label_history(self, run_id: str) -> list[Label]:
        """Every label the run's labels file holds, oldest first."""
        return await asyncio.to_thread(_read_labels, self.labels_path(run_id))

    async def labels(self, run_id: str) -> dict[int, Label]:
        """The latest label of each labelled flag of `run_id`, by seq."""
        return await self._index.labels(run_id)

    async def score_units(
        self, origins: Sequence[str] | None = None, *, latest: bool = True
    ) -> list[UnitRow]:
        return await self._index.score_units(origins, latest=latest)

    async def made_from(self, run_ids: Sequence[str]) -> list[tuple[str, str]]:
        """The runs made from `run_ids` with their kinds: those whose origin is one of them and
        the scores of the flags of a monitor run among them."""
        return await self._index.made_from(run_ids)

    async def indexed(self) -> set[str]:
        """Every run the index holds, as one read sees them."""
        return await self._index.run_ids()

    async def generation(self) -> int:
        """The generation of the index, which a reset changes, as when another process with
        another index version opens the folder and indexes every run again."""
        return await self._index.generation()

    async def ended_before(self, at: str) -> list[str]:
        """The runs that ended before the timestamp `at`."""
        return await self._index.ended_before(at)

    async def costs(self) -> dict[str, tuple[str, str]]:
        """Each run's cost row for the estimate: the head hash it was read at and its data."""
        return await self._index.costs()

    async def put_costs(self, rows: Sequence[tuple[str, str, str]]) -> None:
        await self._index.put_costs(rows)

    async def run(self, run_id: str) -> RunInfo | None:
        info = await self._index.run(run_id)
        if info is None:
            await self._missed(run_id)
        return info

    async def runs_of(self, run_ids: Sequence[str]) -> dict[str, RunInfo]:
        """The runs of `run_ids` the index holds, by run id."""
        return await self._index.runs_of(run_ids)

    async def known(self, run_ids: Sequence[str]) -> set[str]:
        """Which of `run_ids` the index holds."""
        return await self._index.known(run_ids)

    async def runs(
        self,
        *,
        limit: int = 50,
        before: str | None = None,
        kind: str | None = None,
        origin: str | None = None,
        severity: int | None = None,
        category: str | None = None,
        series: str | None = None,
        variant: str | None = None,
        group: str | None = None,
        scenario: str | None = None,
        skip_kinds: Sequence[str] = (),
    ) -> list[RunInfo]:
        """Runs newest first, filtered as `Index.runs` describes. A run held here that a
        reset elsewhere left out is indexed again, as `_reset_elsewhere` says."""
        await self._reset_elsewhere()
        return await self._index.runs(
            scenario=scenario,
            group=group,
            skip_kinds=skip_kinds,
            limit=limit,
            before=before,
            kind=kind,
            origin=origin,
            severity=severity,
            category=category,
            series=series,
            variant=variant,
        )

    async def flags(
        self,
        run_id: str,
        *,
        after: int | None = None,
        limit: int = 100,
        layer: str | None = None,
        category: str | None = None,
        min_importance: int | None = None,
        status: Sequence[str] = (),
        agent_id: str | None = None,
        tainted: bool | None = None,
        since: int | None = None,
    ) -> list[FlagInfo]:
        """A page of a run's logical flags with their statuses, in seq order."""
        found = await self._index.flags(
            run_id,
            after=after,
            limit=limit,
            layer=layer,
            category=category,
            min_importance=min_importance,
            status=status,
            agent_id=agent_id,
            tainted=tainted,
            since=since,
        )
        if not found:
            await self._missed(run_id)
        return found

    async def events(
        self,
        run_id: str,
        *,
        after: int | None = None,
        before: int | None = None,
        limit: int = 100,
        types: Sequence[str] = (),
        agent_id: str | None = None,
        query: str | None = None,
        execs: Sequence[str] = (),
    ) -> list[Event]:
        found = await self._index.events(
            run_id,
            after=after,
            before=before,
            limit=limit,
            types=types,
            agent_id=agent_id,
            query=query,
            execs=execs,
        )
        if not found:
            await self._missed(run_id)
        return found

    async def steps(
        self,
        run_id: str,
        *,
        after: int | None = None,
        limit: int = 100,
        agent_id: str | None = None,
    ) -> list[StepInfo]:
        """A page of a run's agent steps with their tool calls, in seq order."""
        found = await self._index.steps(run_id, after=after, limit=limit, agent_id=agent_id)
        if not found:
            await self._missed(run_id)
        return found

    async def activity(self, run_id: str, execs: Sequence[str]) -> list[ExecActivity]:
        """What each exec left in the log, counted per event type and file op."""
        found = await self._index.activity(run_id, execs)
        if execs and not found:
            await self._missed(run_id)
        return found

    async def type_counts(self, run_id: str) -> dict[str, int]:
        """How many events of each type the run holds."""
        found = await self._index.type_counts(run_id)
        if not found:
            await self._missed(run_id)
        return found

    async def call_costs(self, run_id: str) -> list[CallCost]:
        """What the run's live model calls cost, per role and output schema."""
        found = await self._index.call_costs(run_id)
        if not found:
            await self._missed(run_id)
        return found

    async def listed_calls(self, run_id: str) -> list[ListedCalls]:
        """What the run's live model calls cost at a list price, per profile."""
        found = await self._index.listed_calls(run_id)
        if not found:
            await self._missed(run_id)
        return found

    async def served(self, run_id: str) -> list[Served]:
        """Which providers answered the run's model calls, per requested model."""
        found = await self._index.served(run_id)
        if not found:
            await self._missed(run_id)
        return found

    async def logged_events(
        self,
        run_id: str,
        *,
        after: int = -1,
        before: int | None = None,
        limit: int = 100,
        types: Sequence[str] = (),
        agent_id: str | None = None,
    ) -> list[Event]:
        """The page of a run's events after seq `after` as `events` gives it, with the events
        the log holds past an index that is behind it. For a reader that acts on events just
        written, which the index may not hold yet.

        The log is read first, from the index head on, then the page with the head that bounds
        it in one snapshot. The index only moves on meanwhile, so the two parts leave no gap.
        A head that moved back in between, as a reset by another process or a retake here does,
        would leave one: then both are read again, LOGGED_TRIES times in all, and IndexChanged
        raises."""
        limit = max(1, min(limit, MAX_PAGE))
        for _ in range(LOGGED_TRIES):
            tail, start = await self._past_index(
                run_id, after=after, before=before, types=types, agent_id=agent_id, limit=limit
            )
            async with self._index.snapshot():
                indexed = await self._index.head(run_id)
                page = await self._index.events(
                    run_id, after=after, before=before, limit=limit, types=types, agent_id=agent_id
                )
            if (-1 if indexed is None else indexed[0].seq) >= start.seq:
                break
        else:
            raise IndexChanged(f"run {run_id}: its index head moved back on each read")
        if not tail or len(page) >= limit:
            return page
        last = page[-1].seq if page else -1
        return [*page, *(e for e in tail if e.seq > last)][:limit]

    async def every(self, run_id: str, *, types: Sequence[str] = ()) -> list[Event]:
        """Every event of a run in seq order, read page by page past the index's page cap.

        Each page is read in one snapshot with the run's head and the index's generation. A
        reset of the index, or a head behind one an earlier page found, as a drop or a rebuild
        by another process leaves, would end the read short. The read then starts again, once.
        In that read a reset, or a head behind any found before, raises IndexChanged."""
        floor = -1
        for read in range(2):
            out: list[Event] = []
            cursor: int | None = None
            generation: int | None = None
            while True:
                page, head, now = await self._page(run_id, cursor, MAX_PAGE, types)
                generation = now if generation is None else generation
                if now != generation or head < floor:
                    break
                floor = head
                if not page:
                    if not out:
                        await self._missed(run_id)
                    return out
                out.extend(page)
                cursor = page[-1].seq
            if not read:
                log.warning("run %s: the index changed while it was read; it is read again", run_id)
        raise IndexChanged(f"run {run_id}: the index changed while it was read")

    async def pages(
        self, run_id: str, *, limit: int = MAX_PAGE, types: Sequence[str] = ()
    ) -> AsyncIterator[list[Event]]:
        """Every event of a run in seq order, a page at a time, for a reader that acts on each
        page as it comes and so cannot start again. Each page is read as `every` reads one: a
        reset of the index, or a head behind one an earlier page found, raises IndexChanged."""
        cursor: int | None = None
        generation: int | None = None
        floor = -1
        while True:
            page, head, now = await self._page(run_id, cursor, limit, types)
            generation = now if generation is None else generation
            if now != generation or head < floor:
                raise IndexChanged(f"run {run_id}: the index changed while it was read")
            floor = head
            if not page:
                if cursor is None:
                    await self._missed(run_id)
                return
            yield page
            cursor = page[-1].seq

    async def _page(
        self, run_id: str, after: int | None, limit: int, types: Sequence[str]
    ) -> tuple[list[Event], int, int]:
        """A page of the run's events after seq `after`, the run's head, -1 for none, and the
        generation of the index, all read in one snapshot."""
        async with self._index.snapshot() as generation:
            indexed = await self._index.head(run_id)
            page = await self._index.events(run_id, after=after, limit=limit, types=types)
        return page, -1 if indexed is None else indexed[0].seq, generation

    async def samples(
        self,
        run_id: str,
        *,
        agent_id: str | None = None,
        ts_from: int | None = None,
        ts_to: int | None = None,
        after: int | None = None,
        limit: int = MAX_PAGE,
        by_seq: bool = False,
    ) -> list[SampleWindow]:
        """The resource timeline of a run, one row per sandbox second, by start then seq, or
        by seq alone with `by_seq`. `after` is the seq of the last window of the page before."""
        found = await self._index.samples(
            run_id,
            agent_id=agent_id,
            ts_from=ts_from,
            ts_to=ts_to,
            after=after,
            limit=limit,
            by_seq=by_seq,
        )
        if not found:
            await self._missed(run_id)
        return found

    async def verify(self, run_id: str) -> Verification:
        """Check a run's log and blobs as `verify_run` does, then its index: every event up to
        the last it holds, and all the log holds once an index write failed here. A shorter
        index is not an error otherwise, since a write may be under way.

        The index head is read before the log, with the count of the events the index holds up
        to it, in one read: a rebuild in another process empties the index before or after
        both. A store writes each batch to the log before it indexes it, so the log of a live
        run is at or past that head, whichever process writes it, and must hold the head's
        event where the index says."""
        indexed = await self._index.held(run_id)
        head, count = (None, 0) if indexed is None else indexed
        result = await asyncio.to_thread(
            verify_run, self._dir(run_id), where=f"the folder of run {run_id}"
        )
        if result.error is not None:
            return result
        held = 0 if head is None else head.seq + 1
        error = None
        if held > result.events:
            error = f"log has {result.events} events, the index recorded {held}"
        elif head is not None and not await asyncio.to_thread(
            checkpoint_ok, self._log(run_id), head
        ):
            error = "the last event the index holds is not the log's"
        elif count != held:
            error = f"the index has {count} of the {held} events up to its last: it has a gap"
        elif held < result.events and run_id in self._lags:
            error = f"the index holds {held} of the log's {result.events} events"
        return result if error is None else replace(result, error=error)

    async def rebuild(self) -> None:
        """Drop the index and rebuild it from every run log, accepting each log as it is."""
        await self._index.reset()
        self._generation = await self._index.generation()
        await self.sync()

    async def sync(self) -> None:
        """Index whatever the run logs hold beyond the index, and name each variant it lost. A
        run the index cannot take is logged and caught up later, and the other runs go on."""
        await self._lost_variants()
        for run_id in self._run_ids():
            try:
                async with self._still(run_id):
                    caught = await self._index_log(run_id)
            except RunCorrupt as e:
                log.error("%s", e)
                continue
            error = None if caught is None else caught[1]
            if error is not None and not (
                error.reason == "incomplete line" and tail_only(self._log(run_id), error.offset)
            ):
                log.warning("run %s: %s", run_id, error)
            labels = await asyncio.to_thread(_read_labels, self._dir(run_id) / LABELS)
            try:
                await self._index.put_labels(labels)
            except Exception as e:
                log.error("run %s: its labels are not indexed: %s", run_id, e)

    async def _lost_variants(self) -> None:
        """Name the variant of each run the index holds sealed with none, from its truth file.
        `put_truth` names it in an index write after the seal, which a power cut can lose, and
        a catch-up does not index the seal again. A variant the index names came from that
        file, which the truth hash in run.started fixes, so those files are not read."""
        unnamed = await self._index.unnamed()

        def read() -> dict[str, str]:
            found: dict[str, str] = {}
            for run_id in unnamed:
                truth = _read_truth(self._dir(run_id)) if is_run_id(run_id) else None
                variant = None if truth is None else _variant(truth)
                if variant is not None:
                    found[run_id] = variant
            return found

        for run_id, variant in (await asyncio.to_thread(read)).items():
            try:
                await self._index.set_variant(run_id, variant)
            except Exception as e:
                log.error("run %s: its variant is not indexed: %s", run_id, e)

    async def _writer(self, run_id: str) -> _Writer:
        async with self._opening(run_id):
            writer = self._writers.get(run_id)
            if writer is not None:
                return writer
            if run_id in self._ingested:
                raise RuntimeError(f"run {run_id} is ingested here, not written")
            path = self._log(run_id)
            if not path.is_file():
                raise KeyError(f"unknown run {run_id}")
            file = LogFile(path)
            truncated: LogTruncated | None = None
            try:
                head, _, error = await asyncio.to_thread(scan, path, run_id)
                await self._index_log(run_id, mine=True)
                if error is not None:
                    if not await asyncio.to_thread(tail_only, path, error.offset):
                        raise error
                    # stored before they are cut, so a full disk or a crash in between loses
                    # nothing: the next open finds the same tail
                    dropped = await asyncio.to_thread(file.tail, error.offset)
                    ref = await self.put_blob(run_id, dropped)
                    await asyncio.to_thread(file.truncate, error.offset)
                    log.warning("run %s: cut %d bytes off the log: %s", run_id, len(dropped), error)
                    if head.seq >= 0 and not head.finished:
                        # written with the batch this writer was opened for, and with the
                        # next one when that write fails. A crash before it loses the record
                        truncated = LogTruncated(
                            offset=error.offset, dropped=ref, reason=error.reason
                        )
            except BaseException:
                file.close()
                raise
            writer = _Writer(file, head, truncated=truncated)
            self._writers[run_id] = writer
        return writer

    async def _catch_up(self, run_id: str, *, mine: bool = False) -> tuple[Head, ChainError | None]:
        """Index verified events past the index head, up to the first one the index cannot take.
        When the log lost that head, a run whose log a writer or sink here holds, or held when
        it found that, is indexed again from its log; any other is RunCorrupt. FileNotFoundError
        when the run has no log, as when another process deleted it, even after its log was
        read here.

        A log that a writer elsewhere holds is left to that writer, which indexes each batch
        once it synced it: lines read here could be ones it has not synced and cuts when the
        sync fails, and the index would hold events the log does not. So nothing is indexed
        while one holds the log, and what was read with none is indexed only once the log is
        `settled`. `mine` says the caller opens the log's writer or sink and holds its lock."""
        path = self._log(run_id)
        head = Head()
        indexed = await self._index.head(run_id)
        mine = mine or self._open(run_id)
        if not mine and await asyncio.to_thread(held, path):
            return (head if indexed is None else indexed[0]), None
        again = True
        if indexed is not None:
            head, status = indexed
            if status == "corrupt" or not await asyncio.to_thread(checkpoint_ok, path, head):
                if not self.holds(run_id):
                    await self._take_back(run_id)
                    raise FileNotFoundError(path)
                if not self._owns(run_id):
                    if status != "corrupt":
                        await self._index.mark_corrupt(run_id)
                    raise RunCorrupt(
                        f"run {run_id}: the log no longer holds event {head.seq}, which the index"
                        " recorded. To index the log as it is, stop every aims process that uses"
                        f" the folder of runs. Then delete {INDEX} with its -wal and -shm files in"
                        " that folder. The next start indexes every log again"
                    )
                await self._retake(run_id)
                head = Head()
        while True:
            chunk, error = await asyncio.to_thread(_take, path, run_id, head, CHUNK)
            if chunk and not mine and not await asyncio.to_thread(settled, path, chunk[-1][1]):
                if not self.holds(run_id):
                    await self._take_back(run_id)
                    raise FileNotFoundError(path)
                if again and not await asyncio.to_thread(held, path):
                    # a writer cut what was read and went: the log is read once more
                    again = False
                    continue
                return head, None
            if chunk:
                try:
                    events = [Event.model_validate(e) for e, _ in chunk]
                    await self._indexed(run_id, events, chunk[-1][1])
                    whole = True
                except Exception:
                    if len(chunk) == 1:
                        raise
                    whole = False
                if not whole:
                    # one event the index cannot take would hold back those before it
                    for e, after in chunk:
                        await self._indexed(run_id, [Event.model_validate(e)], after)
                head = chunk[-1][1]
                if not self.holds(run_id):
                    # deleted by another process after its log was read: take the rows back
                    await self._take_back(run_id)
                    raise FileNotFoundError(path)
            if error is not None or len(chunk) < CHUNK:
                return head, error

    async def _keep_up(self, run_id: str, events: Sequence[Event], head: Head) -> None:
        """Index a batch that reached the log. A run whose index is behind is caught up from the
        log instead, when a try is due, so no batch is indexed past a gap. Never raises: a
        failure leaves the run behind, and the log holds the batch either way. A batch the
        index holds other events for gets the run indexed again from its log, which this store
        holds."""
        lag = self._lags.get(run_id)
        if lag is None:
            try:
                await self._indexed(run_id, events, head)
            except Exception as e:
                self._behind(run_id, e)
                if isinstance(e, IndexDiverged) and (lag := self._lags.get(run_id)) is not None:
                    lag.retake = True
        elif asyncio.get_running_loop().time() >= lag.due:
            try:
                await self._index_log(run_id)
            except RunCorrupt as e:
                log.error("%s", e)

    async def _index_log(
        self, run_id: str, *, mine: bool = False
    ) -> tuple[Head, ChainError | None] | None:
        """`_catch_up`, where a failure leaves the run behind instead of raising and gives None.
        RunCorrupt still raises: the log lost what the index holds. A run another process
        deleted is not behind: it is forgotten, and gives None."""
        try:
            caught = await self._catch_up(run_id, mine=mine)
        except RunCorrupt:
            self._caught_up(run_id)
            raise
        except Exception as e:
            if isinstance(e, FileNotFoundError) and not self.holds(run_id):
                self._forget(run_id)
            else:
                self._behind(run_id, e)
            return None
        lag = self._caught_up(run_id)
        if lag is not None:
            log.warning(
                "run %s: the index caught up with the log after %d tries", run_id, lag.tries
            )
            self._notify(run_id)
        return caught

    def _behind(self, run_id: str, error: Exception) -> None:
        """Note that a run's index stopped short of its log. The run's next write catches it up
        from the log, and so does a task: at once, then after waits that double from RETRY_S to
        RETRY_MAX_S. The first failure in a row logs an error, the later ones a warning each
        time their count doubles."""
        if self._closed:
            return
        lag = self._lags.get(run_id)
        if lag is None:
            log.error(
                "run %s: the index stopped short of the log, which holds every event; it catches"
                " up from the log",
                run_id,
                exc_info=error,
            )
            self._lag(run_id)
            return
        lag.tries += 1
        lag.wait = min(max(lag.wait * 2, RETRY_S), RETRY_MAX_S)
        lag.due = asyncio.get_running_loop().time() + lag.wait
        if lag.tries & (lag.tries - 1) == 0:
            log.warning(
                "run %s: the index is still behind the log after %d tries: %s",
                run_id,
                lag.tries,
                error,
            )

    def _lag(self, run_id: str) -> _Lag | None:
        """The run's lag, made with the task that heals it when there is none; None once the
        store closed."""
        lag = self._lags.get(run_id)
        if lag is None and not self._closed:
            lag = self._lags[run_id] = _Lag()
            lag.task = asyncio.create_task(self._heal(run_id, lag))
        return lag

    async def _missed(self, run_id: str) -> None:
        """Note a read of the index that found no run `run_id`. When a writer or sink here
        holds this run, the index may have been reset elsewhere: see `_reset_elsewhere`."""
        if self._open(run_id):
            await self._reset_elsewhere()

    async def _reset_elsewhere(self) -> None:
        """Another process that resets the index, as one with another index VERSION does at
        its open, indexes every run again but those whose log a writer holds, which it leaves
        to that writer. When the index's generation changed, every run a writer or sink here
        holds is indexed again from its log, at once. With none held here nothing is read."""
        if not any(self._open(r) for r in {*self._writers, *self._sinks}):
            return
        generation = await self._index.generation()
        if generation == self._generation:
            return
        self._generation = generation
        held = sorted(r for r in {*self._writers, *self._sinks} if self._open(r))
        log.warning(
            "the index was reset elsewhere; %d run(s) held here are indexed again", len(held)
        )
        for held_id in held:
            self._lag(held_id)

    def _open(self, run_id: str) -> bool:
        """Whether a writer or sink here holds the run's log."""
        handle = self._writers.get(run_id) or self._sinks.get(run_id)
        return handle is not None and not handle.closed

    def _owns(self, run_id: str) -> bool:
        """Whether a writer or sink here holds the run's log, or held it when it found the
        index holding events the log does not. Then the log is the run's whole record: each
        catch-up of a run with an open handle holds its lock, so the log stays still, the open
        checked the index against the log, and each line the log lost since was of a batch
        that handle cut."""
        lag = self._lags.get(run_id)
        return self._open(run_id) or (lag is not None and lag.retake)

    async def _retake(self, run_id: str) -> None:
        """Drop the index rows of a run that hold events its log does not: lines a failed write
        cut off the log, which another process read and indexed before or after the cut. The
        catch-up that calls then indexes the run from the start of its log, and its labels come
        back from their file. Until it is done the run counts as behind, so verify says so, and
        the run's heal does again a retake cut short."""
        log.warning(
            "run %s: the index holds events its log does not, which a failed write cut off it;"
            " the run is indexed again from its log",
            run_id,
        )
        if (lag := self._lag(run_id)) is not None:
            lag.retake = True
        await self._index.drop(run_id)
        labels = await asyncio.to_thread(_read_labels, self._dir(run_id) / LABELS)
        await self._index.put_labels(labels)

    async def _heal(self, run_id: str, lag: _Lag) -> None:
        """Catch a lagging run's index up from its log at each time `lag` is due, with the log
        held still, until it works or the lag is dropped."""
        loop = asyncio.get_running_loop()
        while self._lags.get(run_id) is lag:
            await asyncio.sleep(max(0.0, lag.due - loop.time()))
            if self._lags.get(run_id) is not lag or loop.time() < lag.due:
                continue
            async with self._still(run_id):
                if self._lags.get(run_id) is lag:
                    try:
                        await self._index_log(run_id)
                    except RunCorrupt as e:
                        log.error("%s", e)

    def _caught_up(self, run_id: str) -> _Lag | None:
        """Forget a run's lag and stop its task, unless that task is the caller."""
        lag = self._lags.pop(run_id, None)
        if lag is not None and lag.task is not None and lag.task is not asyncio.current_task():
            lag.task.cancel()
        return lag

    async def _drop_lag(self, run_id: str) -> None:
        """Forget a run's lag and wait until its task has stopped."""
        lag = self._caught_up(run_id)
        if lag is not None and lag.task is not None and lag.task is not asyncio.current_task():
            await asyncio.gather(lag.task, return_exceptions=True)

    async def _hashes(self, run_id: str, first: int, last: int) -> dict[int, str]:
        """The hash of each logged event of a run from seq `first` to `last`: from the index, and
        from the log past the index head while the index is behind."""
        stored = await self._index.hashes(run_id, first, last)
        if len(stored) > last - first:
            return stored
        indexed = await self._index.head(run_id)
        start = Head() if indexed is None else indexed[0]

        def read() -> dict[int, str]:
            out: dict[int, str] = {}
            after = start
            while after.seq < last:
                chunk, error = _take(self._log(run_id), run_id, after, CHUNK)
                for _, after in chunk:
                    if first <= after.seq <= last:
                        out[after.seq] = after.hash
                if error is not None or len(chunk) < CHUNK:
                    break
            return out

        return await asyncio.to_thread(read) | stored

    def _notify(self, run_id: str) -> None:
        signal = self._signals.pop(run_id, None)
        if signal is not None:
            signal.set()
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()
        for listener in self.listeners:
            listener(run_id)

    def _discard(self, run_id: str, writer: _Writer) -> None:
        _close(writer)
        if self._writers.get(run_id) is writer:
            del self._writers[run_id]

    def _run_ids(self) -> list[str]:
        return _run_ids(self.root)

    def _dir(self, run_id: str) -> Path:
        if not is_run_id(run_id):
            raise KeyError(f"not a run id: {run_id!r}")
        return self.root / run_id

    def _log(self, run_id: str) -> Path:
        return self._dir(run_id) / LOG

    def blobs(self, run_id: str) -> BlobStore:
        """The blob store of a run whose directory exists."""
        return self._blobs(run_id)

    def _blobs(self, run_id: str) -> BlobStore:
        run_dir = self._dir(run_id)
        if not run_dir.is_dir():
            raise KeyError(f"unknown run {run_id}")
        return BlobStore(run_dir / BLOBS)

    async def search(
        self,
        query: str,
        *,
        limit: int = 100,
        before: int | None = None,
        skip_kinds: Sequence[str] = (),
    ) -> tuple[list[Event], int | None]:
        """Events of every run whose text holds `query`, newest first, and the cursor of the
        next page, leaving out runs of `skip_kinds`."""
        return await self._index.search(query, limit=limit, before=before, skip_kinds=skip_kinds)


async def logged_events(
    store: EventStore,
    run_id: str,
    *,
    after: int = -1,
    before: int | None = None,
    limit: int = 100,
    types: Sequence[str] = (),
    agent_id: str | None = None,
) -> list[Event]:
    """The page of a run's events after seq `after` as `store.events` gives it, with the events
    the log holds past an index that is behind it. For a reader that acts on events just
    written, which the index may not hold yet."""
    return await store.logged_events(
        run_id, after=after, before=before, limit=limit, types=types, agent_id=agent_id
    )


class _Unnamed(str):
    """The JSON text of a sha256 a hand-made log gives as no string, such as a list. BlobStore
    refuses a str subclass for a name, so it is a bad blob and no file is opened for it."""


def verify_run(run_dir: Path, *, where: str | None = None) -> Verification:
    """Check the whole chain of one run and every blob it references. `where` names the folder
    in an error, for a reader who must not learn the path."""
    run_id = run_dir.name
    try:
        head, refs, chain_error = scan(run_dir / LOG, run_id)
    except FileNotFoundError:
        head, refs, chain_error = Head(), {}, None
        error: str | None = f"no {LOG} in {where or run_dir}"
    else:
        error = None if chain_error is None else str(chain_error)
    torn = (
        chain_error is not None
        and chain_error.reason == "incomplete line"
        and tail_only(run_dir / LOG, chain_error.offset)
    )
    if error is None and head.seq < 0:
        error = "log is empty"
    missing: list[str] = []
    bad: list[str] = []
    wrong: list[str] = []
    blobs = BlobStore(run_dir / BLOBS)
    # a hand-made log may name a blob by something other than a sha256, even by no string
    for sha256, stated in sorted(refs.items(), key=lambda ref: str(ref[0])):
        try:
            path = blobs.path(sha256)
        except BlobError:
            bad.append(str(sha256))
            continue
        if not path.is_file():
            missing.append(sha256)
        elif (size := holds_blob(path)) is None:
            bad.append(sha256)
        elif stated != {size}:
            wrong.append(sha256)
    return Verification(
        run_id=run_id,
        events=head.seq + 1,
        head=head.hash,
        finished=head.finished,
        error=error,
        missing_blobs=tuple(missing),
        bad_blobs=tuple(bad),
        torn=torn,
        wrong_sizes=tuple(wrong),
    )


def scan(path: Path, run_id: str) -> tuple[Head, dict[str, set[int | None]], ChainError | None]:
    """Verify a whole log. Returns the last good head, the blobs referenced with the sizes their
    references state, and the first error."""
    head = Head()
    refs: dict[str, set[int | None]] = {}
    try:
        for event, after in read_events(path, run_id, Head()):
            for sha256, size in blob_sizes(event["type"], event["data"]):
                name = sha256 if type(sha256) is str else _Unnamed(json.dumps(sha256))
                # a size that is no count is never a blob's
                refs.setdefault(name, set()).add(size if type(size) is int else None)
            head = after
    except ChainError as e:
        return head, refs, e
    return head, refs, None


def _follow_all(
    head: Head, lines: Sequence[bytes], run_id: str
) -> tuple[list[Event], Head, IngestError | None]:
    start = head
    events: list[Event] = []
    for line in lines:
        try:
            body, head = follow(head, line, run_id=run_id)
            event = Event.model_validate(body)
            _check_known(event)
        except ChainError as e:
            kind = Diverged if e.reason.startswith("prev_hash") else Invalid
            return [], start, kind(f"event {e.seq}: {e.reason}", start)
        except ValueError as e:
            return [], start, Invalid(f"event {head.seq}: {e}", start)
        events.append(event)
    return events, head, None


def _check_known(event: Event) -> None:
    """The index reads the time of every event in UTC and these two payloads, so they must be
    valid."""
    try:
        event.ts.astimezone(UTC)
    except OverflowError:
        raise ValueError("its time is past what UTC holds") from None
    if event.type == RunStarted.type:
        RunStarted.model_validate(event.data)
    elif event.type == RunFinished.type:
        RunFinished.model_validate(event.data)


def _take(
    path: Path, run_id: str, head: Head, n: int
) -> tuple[list[tuple[dict[str, Any], Head]], ChainError | None]:
    """Up to `n` verified events of a log after `head`, and the error that cut them short."""
    out: list[tuple[dict[str, Any], Head]] = []
    events = read_events(path, run_id, head)
    try:
        for item in events:
            out.append(item)
            if len(out) == n:
                break
    except ChainError as e:
        return out, e
    finally:
        events.close()
    return out, None


def _clear(grave: Path) -> None:
    """Delete a grave; one that will not go is logged and left for the next open."""
    try:
        shutil.rmtree(grave)
    except OSError as e:
        if grave.exists():
            log.warning("%s stays until the next open: %s", grave, e)


def _note_space(error: Exception, path: Path) -> None:
    """Note on `error` when the disk that holds `path` is full. SQLite then says only `unable to
    open database file` or `disk I/O error`."""
    try:
        free = shutil.disk_usage(path).free
    except OSError:
        return
    if free < LOW_SPACE:
        error.add_note(f"likely cause: the disk that holds {path} is full ({free} bytes free)")


def _writable(root: Path) -> bool:
    """Whether this user may write the folder of runs and the index in it, if there is one."""
    index = root / INDEX
    return os.access(root, os.W_OK) and (not index.exists() or os.access(index, os.W_OK))


def _close(writer: _Writer | _Sink) -> None:
    if not writer.closed:
        writer.closed = True
        writer.file.close()


def is_run_id(name: str) -> bool:
    try:
        return str(uuid.UUID(name)) == name
    except ValueError:
        return False


def _read_truth(run_dir: Path) -> dict[str, Any] | None:
    try:
        value = json.loads((run_dir / TRUTH).read_bytes())
    except OSError, ValueError:
        return None
    return value if isinstance(value, dict) else None


def _variant(truth: dict[str, Any]) -> str | None:
    variant = truth.get("variant")
    return variant if isinstance(variant, str) else None


def _same_file(path: Path, data: bytes) -> bool:
    try:
        return path.read_bytes() == data
    except OSError:
        return False


def _write_private(path: Path, data: bytes) -> None:
    """Write `data` to `path` mode 0600, whole or not at all. When its name could not be made
    durable the file is taken away again, so a call that raised left none and the next one
    writes it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    try:
        sync_dir(path.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        raise


def _append_line(path: Path, line: bytes) -> None:
    """Append `line`, which ends with a newline, to `path`, whole or not at all. A tail an
    earlier crash left without its newline gets one first, so `line` stays a line of its own."""
    new = not path.exists()
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            line = b"\n" + line
        try:
            write_all(fd, line)
            os.fsync(fd)
        except BaseException:
            os.ftruncate(fd, size)
            raise
    finally:
        os.close(fd)
    if new:
        sync_dir(path.parent)


def _run_ids(root: Path) -> list[str]:
    names = (p.name for p in root.iterdir() if (p / LOG).is_file())
    return sorted(name for name in names if is_run_id(name))


def _read_labels(path: Path) -> list[Label]:
    """The labels a run's labels file holds; lines that do not read are skipped, as UTF-8 or
    as a label."""
    try:
        data = path.read_bytes()
    except OSError:
        return []
    out: list[Label] = []
    for line in data.splitlines():
        try:
            out.append(Label.model_validate_json(line))
        except ValueError:
            log.warning("%s: a line does not read as a label", path)
    return out
