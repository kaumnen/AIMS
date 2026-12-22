import asyncio
import contextlib
import errno
import fcntl
import gzip
import importlib.util
import io
import json
import logging
import os
import re
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, Self

import aiodocker
import aiohttp
import pytest
from typer.testing import CliRunner

from aims.cli import app
from aims.sandbox import docker as docker_module
from aims.sandbox import execs, images
from aims.sandbox.docker import DockerBackend, SandboxError
from aims.sandbox.images import context, ensure_built, ensure_image, ensure_pulled

pytestmark = pytest.mark.anyio

DEFAULT = {"AIMS_IMAGE_REGISTRY": "ghcr.io/kaumnen"}
DIGEST = "sha256:" + "ab" * 32
ROOT = Path(__file__).resolve().parents[2]


class Images:
    """Docker's image API, with builds and pulls that take a while. `published` is what the
    registry holds."""

    def __init__(self) -> None:
        self.tags: set[str] = set()
        self.published: set[str] = set()
        self.builds = 0
        self.pulls: list[str] = []
        self.pull_error: aiodocker.DockerError | None = None

    async def inspect(self, tag: str) -> dict[str, Any]:
        if tag not in self.tags:
            raise aiodocker.DockerError(404, "no such image")
        return {"Id": "sha256:local", "RepoDigests": []}

    async def build(self, *, tag: str, **_: Any) -> None:
        self.builds += 1
        await asyncio.sleep(0.3)
        self.tags.add(tag)

    async def pull(self, ref: str, *, tag: str | None = None) -> list[Any]:
        ref = f"{ref}@{tag}" if tag else ref
        self.pulls.append(ref)
        await asyncio.sleep(0.3)
        if self.pull_error is not None:
            raise self.pull_error
        if ref not in self.published:
            raise aiodocker.DockerError(404, f"{ref}: not found")
        self.tags.add(ref)
        return []

    async def tag(self, name: str, repo: str, *, tag: str | None = None) -> bool:
        if name not in self.tags:
            raise aiodocker.DockerError(404, f"No such image: {name}")
        self.tags.add(f"{repo}:{tag}")
        return True

    async def delete(self, name: str) -> None:
        if name not in self.tags:
            raise aiodocker.DockerError(404, f"No such image: {name}")
        self.tags.remove(name)


class Ended:
    """The progress of a build or pull that has ended."""

    def __init__(self) -> None:
        self.content = self

    async def readline(self) -> bytes:
        return b""

    def close(self) -> None:
        pass


class Docker:
    def __init__(self) -> None:
        self.images = Images()

    @contextlib.asynccontextmanager
    async def _query(
        self, path: str, method: str, *, params: dict[str, str], **_: Any
    ) -> AsyncGenerator[Ended]:
        """The builds and pulls `images` sends, made by the fake image API."""
        if path == "build":
            await self.images.build(tag=params["t"])
        else:
            await self.images.pull(params["fromImage"], tag=params["tag"])
        yield Ended()


async def test_builds_of_one_image_at_once_build_it_once() -> None:
    docker: Any = Docker()
    context = uuid.uuid4().bytes
    tags = await asyncio.gather(*(ensure_built(docker, context) for _ in range(3)))
    assert len(set(tags)) == 1
    assert tags[0] in docker.images.tags
    assert docker.images.builds == 1
    assert docker.images.pulls == []


async def test_a_failed_build_raises() -> None:
    docker: Any = Docker()

    async def broken(**_: Any) -> None:
        raise aiodocker.DockerError(500, "no space left")

    docker.images.build = broken
    with pytest.raises(aiodocker.DockerError):
        await ensure_built(docker, uuid.uuid4().bytes)


@pytest.mark.parametrize("call", ["build", "pull"])
async def test_a_build_or_pull_whose_progress_ends_with_no_image_raises(call: str) -> None:
    """aiodocker reads a connection the daemon dropped as the end of the progress."""
    docker: Any = Docker()

    async def cut(*_: Any, **__: Any) -> list[Any]:
        return []

    docker.images.build = docker.images.pull = cut
    context = uuid.uuid4().bytes
    work = ensure_built(docker, context) if call == "build" else ensure_pulled(docker, "x:1")
    with pytest.raises(aiodocker.DockerError):
        await work


class Daemon:
    """A Docker daemon on a local port with the image calls `images` makes. It cuts the
    progress of each call in `cut`, `build` or `images/create`, after its first line, as a
    daemon that dies or restarts does."""

    def __init__(self, cut: set[str]) -> None:
        self.cut = cut
        self.tags: set[str] = set()
        self.calls: list[str] = []

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode()
                method, target, _ = head.split(" ", 2)
                if size := re.search(r"(?im)^content-length: *(\d+)", head):
                    await reader.readexactly(int(size[1]))
                url = urllib.parse.urlsplit(target)
                path = urllib.parse.unquote(url.path).removeprefix("/v1.45/")
                query = dict(urllib.parse.parse_qsl(url.query))
                if not await self.answer(method, path, query, writer):
                    break
        writer.close()

    async def answer(
        self, method: str, path: str, query: dict[str, str], writer: asyncio.StreamWriter
    ) -> bool:
        """Answer one call; False once the connection is cut."""
        if path in ("build", "images/create"):
            self.calls.append(path)
            writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            line = b'{"status":"working"}\n'
            writer.write(b"%x\r\n%s\r\n" % (len(line), line))
            await writer.drain()
            if path in self.cut:
                return False
            self.tags.add(query["t"] if path == "build" else f"{query['fromImage']}@{query['tag']}")
            writer.write(b"0\r\n\r\n")
            return True
        name = path.removeprefix("images/").removesuffix("/json").removesuffix("/tag")
        if name not in self.tags:
            body, status = {"message": f"No such image: {name}"}, "404 Not Found"
        elif path.endswith("/tag"):
            self.tags.add(f"{query['repo']}:{query['tag']}")
            body, status = {}, "201 Created"
        else:
            body, status = {"Id": "sha256:local", "RepoDigests": []}, "200 OK"
        data = json.dumps(body).encode()
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(data)}\r\n\r\n".encode()
            + data
        )
        return True


@contextlib.asynccontextmanager
async def serving(cut: set[str]) -> AsyncGenerator[tuple[Daemon, aiodocker.Docker]]:
    daemon = Daemon(cut)
    server = await asyncio.start_server(daemon.serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    docker = aiodocker.Docker(url=f"tcp://127.0.0.1:{port}", api_version="v1.45")
    try:
        yield daemon, docker
    finally:
        await docker.close()
        server.close()
        server.close_clients()
        await server.wait_closed()


@pytest.mark.parametrize("call", ["build", "pull"])
async def test_a_build_or_pull_stream_the_daemon_cuts_raises_a_docker_error(call: str) -> None:
    """aiohttp raises its own error for a stream cut midway, which callers do not catch."""
    async with serving({"build", "images/create"}) as (daemon, docker):
        context = uuid.uuid4().bytes
        work = ensure_built(docker, context) if call == "build" else ensure_pulled(docker, "x:1")
        with pytest.raises(aiodocker.DockerError) as caught:
            await work
        assert isinstance(caught.value.__cause__, aiohttp.ClientPayloadError)
        assert daemon.calls == ["build" if call == "build" else "images/create"]


async def test_an_asset_image_whose_pull_is_cut_is_built(pin: Callable[..., str]) -> None:
    tag = pin("tracer")
    async with serving({"images/create"}) as (daemon, docker):
        assert await ensure_image(docker, "tracer", env=DEFAULT) == tag
        assert daemon.calls == ["images/create", "build"]
        assert tag in daemon.tags


async def test_a_tracer_whose_image_stream_is_cut_is_unavailable(
    pin: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`DockerBackend.open` falls back to snapshot audit on the same errors."""
    pin("tracer")
    monkeypatch.setenv("AIMS_IMAGE_REGISTRY", DEFAULT["AIMS_IMAGE_REGISTRY"])
    async with serving({"build", "images/create"}) as (daemon, docker):
        backend = DockerBackend(
            docker, arch="amd64", labels={}, toolbox=("aims-toolbox:x", "v"), tracer=None
        )
        with pytest.raises(SandboxError, match="kernel audit unavailable"):
            await backend.restart_tracer()
        assert daemon.calls == ["images/create", "build"]


def held(tag: str) -> bool:
    """Whether a build of `tag` holds the host lock now."""
    try:
        fd = os.open(images._lock_path(tag), os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


class Endless:
    """The progress of a build or pull that never ends. Each close records whether the build
    lock of `tag` is held then."""

    def __init__(self, tag: str) -> None:
        self.content = self
        self.tag = tag
        self.reading = asyncio.Event()
        self.closes: list[bool] = []

    async def readline(self) -> bytes:
        self.reading.set()
        await asyncio.Event().wait()
        return b""

    def close(self) -> None:
        self.closes.append(held(self.tag))


@pytest.fixture
def lock_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A temp dir of the test's own, where the build locks go."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


async def test_builds_leave_no_lock_file(lock_dir: Path) -> None:
    docker: Any = Docker()
    contexts = [uuid.uuid4().bytes for _ in range(3)]
    await asyncio.gather(*(ensure_built(docker, c) for c in [*contexts, *contexts]))
    assert docker.images.builds == 3

    async def broken(**_: Any) -> None:
        raise aiodocker.DockerError(500, "no space left")

    docker.images.build = broken
    with pytest.raises(aiodocker.DockerError):
        await ensure_built(docker, uuid.uuid4().bytes)
    docker.images.build = lambda **_: asyncio.Event().wait()
    task = asyncio.create_task(ensure_built(docker, uuid.uuid4().bytes))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert os.listdir(lock_dir) == []


async def test_a_waiter_whose_lock_file_went_waits_for_the_next_holder(lock_dir: Path) -> None:
    """The waiter locks the file the first holder removed; the newcomer locked a new one."""
    inside: list[str] = []
    most = 0
    first_in = asyncio.Event()
    first_out = asyncio.Event()

    async def hold(name: str, poll: float, out: asyncio.Event | None = None) -> None:
        nonlocal most
        async with images._host_lock("aims-env:race", poll=poll):
            inside.append(name)
            most = max(most, len(inside))
            if name == "first":
                first_in.set()
            await (out.wait() if out is not None else asyncio.sleep(0.3))
            inside.remove(name)

    first = asyncio.create_task(hold("first", 0.01, first_out))
    await first_in.wait()
    waiter = asyncio.create_task(hold("waiter", 0.3))
    await asyncio.sleep(0.05)
    first_out.set()
    await first
    newcomer = asyncio.create_task(hold("newcomer", 0.01))
    await asyncio.gather(waiter, newcomer)
    assert most == 1
    assert os.listdir(lock_dir) == []


async def test_a_build_lock_file_is_one_every_user_can_lock(lock_dir: Path) -> None:
    """A lock needs only a read-only fd, so the file is readable by all, whatever the umask."""
    mask = os.umask(0o077)
    try:
        async with images._host_lock("aims-env:users"):
            found = os.lstat(images._lock_path("aims-env:users"))
    finally:
        os.umask(mask)
    assert stat.S_ISREG(found.st_mode)
    assert stat.S_IMODE(found.st_mode) == 0o644


async def test_a_build_lock_file_another_user_left_is_locked(
    lock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This user cannot write another user's file, and Linux's fs.protected_regular refuses an
    open with O_CREAT of it in a sticky folder such as /tmp."""
    path = images._lock_path("aims-env:users")
    path.touch()
    path.chmod(0o444)
    real = os.open

    def protected(file: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if flags & os.O_CREAT and not flags & os.O_EXCL and os.path.lexists(file):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(file))
        return real(file, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", protected)
    async with images._host_lock("aims-env:users"):
        assert held("aims-env:users")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file whatever its mode")
async def test_a_build_lock_file_another_user_just_made_is_locked_once_readable(
    lock_dir: Path,
) -> None:
    """Its maker sets its mode just after it makes it, as the umask can take the read bits of
    others away. A file of this user's with no read bits stands in for it."""
    path = images._lock_path("aims-env:users")
    path.touch()
    path.chmod(0)

    async def lock() -> bool:
        async with images._host_lock("aims-env:users", poll=0.01):
            return held("aims-env:users")

    task = asyncio.create_task(lock())
    await asyncio.sleep(0.1)
    path.chmod(0o644)
    assert await task


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file whatever its mode")
@pytest.mark.timing
async def test_a_build_lock_file_that_stays_unreadable_raises(
    lock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As a file another user left with no read bits for others does."""
    monkeypatch.setattr(images, "UNREADABLE_S", 0.2)
    path = images._lock_path("aims-env:users")
    path.touch()
    path.chmod(0)

    async def lock() -> None:
        async with images._host_lock("aims-env:users", poll=0.01):
            pass

    started = time.monotonic()
    with pytest.raises(images.LockError, match=re.escape(str(path))) as caught:
        await lock()
    assert 0.2 <= time.monotonic() - started < 2
    assert isinstance(caught.value.__cause__, PermissionError)
    assert path.exists()


class Unbuilt:
    """A Docker daemon with no image, so each asset image is built under its build lock."""

    def __init__(self) -> None:
        self.system = self
        self.images = Images()

    async def info(self) -> dict[str, Any]:
        return {"Architecture": "x86_64"}

    async def close(self) -> None:
        pass


@pytest.fixture
def unbuilt(lock_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Unbuilt:
    """The daemon `DockerBackend.open` connects to, with its sweep of what others left stubbed."""
    docker = Unbuilt()

    async def nothing(*_: Any) -> None:
        return None

    monkeypatch.setattr(docker_module, "docker_client", lambda url=None: docker)
    monkeypatch.setattr(docker_module, "_own_container", nothing)
    monkeypatch.setattr(docker_module, "_sweep", nothing)
    return docker


def unreadable(name: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The build lock file of asset image `name` as another user's AIMS 0.2.2 or older left it
    in a shared temp folder: mode 0600, so this user may not open it."""
    monkeypatch.setattr(images, "UNREADABLE_S", 0.05)
    path = images._lock_path(context(name)[0])
    path.touch()
    path.chmod(0)
    return path


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file whatever its mode")
@pytest.mark.parametrize("audit", ["auto", "kernel"])
async def test_a_tracer_whose_build_lock_file_cannot_be_opened_is_unavailable(
    audit: str,
    unbuilt: Unbuilt,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    path = unreadable("tracer", monkeypatch)

    async def toolbox(*_: Any) -> tuple[str, str]:
        return "aims-toolbox:x", "v"

    async def nothing(*_: Any) -> None:
        return None

    monkeypatch.setattr(docker_module, "_toolbox", toolbox)
    monkeypatch.setattr(docker_module, "_remove_old", nothing)
    monkeypatch.setattr(docker_module, "_sampler", nothing)
    why = f"kernel audit unavailable: cannot use the build lock file {re.escape(str(path))}"
    if audit == "kernel":
        with pytest.raises(SandboxError, match=why):
            await DockerBackend.open(audit="kernel")
        return
    with caplog.at_level(logging.WARNING, "aims.sandbox"):
        backend = await DockerBackend.open(audit="auto")
    async with backend:
        assert backend.tracer is None
        with pytest.raises(SandboxError, match=why):
            await backend.restart_tracer()
    warned = [r.getMessage() for r in caplog.records]
    assert any("using snapshot audit" in m and str(path) in m for m in warned), warned


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file whatever its mode")
def test_a_runner_whose_toolbox_build_lock_file_cannot_be_opened_says_why(
    unbuilt: Unbuilt, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = unreadable("toolbox", monkeypatch)
    args = ["runner", "--server", "http://127.0.0.1:9", "--data-dir", str(tmp_path / "data")]
    result = CliRunner().invoke(app, args, env={"AIMS_TOKEN": "x"})
    assert isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == 1
    why = f"error: cannot start the sandbox backend: cannot use the build lock file {path}"
    assert why in result.output


def aged(path: Path, days: float = 2) -> Path:
    """`path`, made `days` days ago if it is not there."""
    path.touch()
    then = time.time() - days * 86400
    os.utime(path, (then, then), follow_symlinks=False)
    return path


def test_old_build_lock_files_no_one_holds_go(
    lock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As versions that never removed one left them, and a holder that was killed."""
    old = aged(images._lock_path("aims-env:old"))
    fresh = aged(images._lock_path("aims-env:fresh"), days=0.9)
    taken = aged(images._lock_path("aims-env:held"))
    other = aged(lock_dir / "aims-other.lock")
    target = aged(lock_dir / "target")
    link = images._lock_path("aims-env:link")
    link.symlink_to(target)
    aged(link)
    fd = os.open(taken, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: uid + 1)
        assert images.remove_old_locks() == []
        monkeypatch.setattr(os, "getuid", lambda: uid)
        assert images.remove_old_locks() == [old]
    finally:
        os.close(fd)
    assert {p.name for p in lock_dir.iterdir()} == {
        p.name for p in (fresh, taken, other, target, link)
    }


async def test_a_waiter_on_a_lock_file_the_sweep_removed_locks_a_new_one(lock_dir: Path) -> None:
    """Its holder, of a version that never removed one, left it; the sweep removes it under
    its lock, as a holder does."""
    tag = "aims-env:swept"
    path = aged(images._lock_path(tag))
    holder = os.open(path, os.O_RDONLY)
    fcntl.flock(holder, fcntl.LOCK_EX)
    inside = asyncio.Event()

    async def wait() -> None:
        async with images._host_lock(tag, poll=0.3):
            assert os.stat(path).st_mtime > time.time() - 60
            assert held(tag)
            inside.set()

    task = asyncio.create_task(wait())
    await asyncio.sleep(0.1)
    assert images.remove_old_locks() == []
    os.close(holder)
    assert images.remove_old_locks() == [path]
    await asyncio.wait_for(task, 5)
    assert inside.is_set()
    assert os.listdir(lock_dir) == []


async def test_a_build_lock_never_follows_a_symlink(lock_dir: Path) -> None:
    path = images._lock_path("aims-env:link")
    target = lock_dir / "target"
    path.symlink_to(target)

    async def lock() -> None:
        async with images._host_lock("aims-env:link"):
            pass

    with pytest.raises(images.LockError, match=os.strerror(errno.ELOOP)):
        await lock()
    assert not target.exists()
    assert path.is_symlink()


RACE = """
import asyncio, os, sys, time
from aims.sandbox.images import _host_lock

async def main(start, seconds, marker):
    while time.time() < start:
        await asyncio.sleep(0.001)
    rounds = overlaps = 0
    while time.time() < start + seconds:
        async with _host_lock("aims-env:race", poll=0.0002):
            rounds += 1
            try:
                os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            except FileExistsError:
                overlaps += 1
                continue
            await asyncio.sleep(0)
            os.unlink(marker)
    print(rounds, overlaps)

asyncio.run(main(float(sys.argv[1]), float(sys.argv[2]), sys.argv[3]))
"""


def test_processes_never_hold_a_build_lock_at_once(tmp_path: Path) -> None:
    """Each holder makes a marker file that a second holder inside at once cannot make."""
    env = {**os.environ, "TMPDIR": str(tmp_path)}
    start = time.time() + 1.5
    args = [sys.executable, "-c", RACE, str(start), "1", str(tmp_path / "inside")]
    procs = [subprocess.Popen(args, env=env, stdout=subprocess.PIPE, text=True) for _ in range(3)]
    counts = [proc.communicate(timeout=60)[0].split() for proc in procs]
    assert [proc.returncode for proc in procs] == [0, 0, 0]
    assert sum(int(rounds) for rounds, _ in counts) > 100
    assert sum(int(overlaps) for _, overlaps in counts) == 0
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("call", ["build", "pull"])
async def test_a_cancelled_build_or_pull_hangs_up_before_the_lock_goes(
    call: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Docker goes on with a build or pull while its connection is open."""
    context = uuid.uuid4().bytes
    tag = images.built_tag(context)
    progress = Endless(tag)
    docker = aiodocker.Docker(url="unix:///nonexistent/docker.sock")

    async def query(path: str, method: str = "GET", **_: Any) -> Any:
        if path in ("build", "images/create"):
            return progress
        raise aiodocker.DockerError(404, "no such image")

    monkeypatch.setattr(docker, "_do_query", query)
    work = ensure_built(docker, context) if call == "build" else ensure_pulled(docker, tag)
    task = asyncio.create_task(work)
    try:
        await asyncio.wait_for(progress.reading.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(progress.closes) == 1
        assert progress.closes[0] == (call == "build")
        assert not held(tag)
    finally:
        await docker.close()


@pytest.fixture
def pin(monkeypatch: pytest.MonkeyPatch) -> Callable[..., str]:
    """Pin asset images as a release would; returns the first image's tag."""

    def pin(*names: str, pins: dict[str, str] | None = None) -> str:
        tags = [context(name)[0] for name in names]
        table = dict.fromkeys(tags, DIGEST) if pins is None else pins
        monkeypatch.setattr(images, "published", lambda: table)
        return tags[0] if tags else ""

    return pin


def by_digest(tag: str, prefix: str = "ghcr.io/kaumnen", digest: str = DIGEST) -> str:
    return f"{prefix}/{tag.partition(':')[0]}@{digest}"


async def test_a_published_asset_image_is_pulled_by_digest_under_the_tag_a_build_would_get(
    pin: Callable[..., str],
) -> None:
    docker: Any = Docker()
    tag = pin("tracer")
    docker.images.published.add(by_digest(tag))
    assert await ensure_image(docker, "tracer", env={}) == tag
    assert tag.startswith("aims-tracer:")
    assert docker.images.pulls == [by_digest(tag)]
    assert tag in docker.images.tags
    assert docker.images.builds == 0


def told(caplog: pytest.LogCaptureFixture) -> list[str]:
    """What a command shows on stderr at its default log level."""
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(("name", "size"), [("tracer", 125), ("toolbox", 2)])
async def test_a_pull_of_a_helper_image_says_what_it_downloads(
    name: str, size: int, pin: Callable[..., str], caplog: pytest.LogCaptureFixture
) -> None:
    docker: Any = Docker()
    tag = pin(name)
    docker.images.published.add(by_digest(tag))
    await asyncio.gather(*(ensure_image(docker, name, env=DEFAULT) for _ in range(3)))
    line = f"pulling {tag} from ghcr.io/kaumnen, about {size} MB"
    assert told(caplog) == [line]
    await ensure_image(docker, name, env=DEFAULT)
    assert told(caplog) == [line]


async def test_a_loaded_helper_image_says_nothing(
    pin: Callable[..., str], caplog: pytest.LogCaptureFixture
) -> None:
    docker: Any = Docker()
    docker.images.tags.add(by_digest(pin("tracer")))
    await ensure_image(docker, "tracer", env=DEFAULT)
    assert told(caplog) == []


async def test_a_pull_of_a_scenario_image_is_told_once(caplog: pytest.LogCaptureFixture) -> None:
    """The agents of a run and the runs of a batch start together."""
    docker: Any = Docker()

    async def pull(ref: str, *, tag: str) -> None:
        docker.images.pulls.append(f"{ref}:{tag}")
        await asyncio.sleep(0.1)
        docker.images.tags.add(f"{ref}:{tag}")

    docker.images.pull = pull
    line = "pulling python:3.13-slim, which can take a few minutes"
    await asyncio.gather(*(ensure_pulled(docker, "python:3.13-slim") for _ in range(3)))
    assert told(caplog) == [line]
    await ensure_pulled(docker, "python:3.13-slim")
    assert told(caplog) == [line]
    # an image that went is pulled and told again
    docker.images.tags.clear()
    await ensure_pulled(docker, "python:3.13-slim")
    assert told(caplog) == [line, line]


async def test_a_build_is_told_once(caplog: pytest.LogCaptureFixture) -> None:
    """A build pulls the base image of its Dockerfile."""
    docker: Any = Docker()
    context = uuid.uuid4().bytes
    (tag, *_) = await asyncio.gather(*(ensure_built(docker, context) for _ in range(3)))
    line = f"building {tag}, which can take a few minutes"
    assert told(caplog) == [line]
    await ensure_built(docker, context)
    assert told(caplog) == [line]


async def test_without_a_pin_nothing_is_pulled_even_when_the_registry_has_the_tag(
    pin: Callable[..., str],
) -> None:
    docker: Any = Docker()
    pin()
    tag = context("tracer")[0]
    docker.images.published.update({f"ghcr.io/kaumnen/{tag}", by_digest(tag)})
    assert await ensure_image(docker, "tracer", env=DEFAULT) == tag
    assert docker.images.pulls == []
    assert docker.images.builds == 1


async def test_a_pin_for_other_asset_files_is_not_used(pin: Callable[..., str]) -> None:
    docker: Any = Docker()
    stale = "aims-tracer:000000000000"
    pin(pins={stale: DIGEST})
    docker.images.published.add(by_digest(stale))
    assert await ensure_image(docker, "tracer", env=DEFAULT) == context("tracer")[0]
    assert docker.images.pulls == []
    assert docker.images.builds == 1


def test_the_pins_come_from_the_release_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(images, "PUBLISHED", tmp_path / "published.json")
    assert images.published() == {}
    (tmp_path / "published.json").write_text(json.dumps({"aims-tracer:abc": DIGEST}))
    assert images.published() == {"aims-tracer:abc": DIGEST}


@pytest.mark.parametrize(
    ("error", "level"),
    [
        (aiodocker.DockerError(404, "ghcr.io/kaumnen/aims-tracer: not found"), logging.INFO),
        (aiodocker.DockerError(500, "error from registry: denied\ndenied"), logging.WARNING),
        (aiodocker.DockerError(500, "dial tcp: connection refused"), logging.WARNING),
        (aiodocker.DockerStreamError("unexpected EOF"), logging.WARNING),
    ],
)
async def test_an_asset_image_the_registry_cannot_give_is_built(
    error: aiodocker.DockerError,
    level: int,
    pin: Callable[..., str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    docker: Any = Docker()
    docker.images.pull_error = error
    tag = pin("tracer")
    with caplog.at_level(logging.INFO, logger="aims.sandbox"):
        assert await ensure_image(docker, "tracer", env=DEFAULT) == tag
    assert docker.images.pulls == [by_digest(tag)]
    assert docker.images.builds == 1
    assert tag in docker.images.tags
    (record,) = [r for r in caplog.records if r.getMessage().startswith("cannot use")]
    assert record.levelno == level
    assert "\n" not in record.getMessage()


async def test_a_pull_that_leaves_no_image_builds(pin: Callable[..., str]) -> None:
    docker: Any = Docker()

    async def cut(ref: str, **_: Any) -> list[Any]:
        docker.images.pulls.append(ref)
        return []

    docker.images.pull = cut
    tag = pin("toolbox")
    assert await ensure_image(docker, "toolbox", env=DEFAULT) == tag
    assert len(docker.images.pulls) == 1
    assert docker.images.builds == 1


async def test_an_unreachable_daemon_is_not_mistaken_for_a_missing_image(
    pin: Callable[..., str],
) -> None:
    docker: Any = Docker()
    docker.images.pull_error = aiodocker.DockerError(900, "Cannot connect to Docker Engine")
    pin("toolbox")
    with pytest.raises(aiodocker.DockerError) as caught:
        await ensure_image(docker, "toolbox", env=DEFAULT)
    assert caught.value.status == 900
    assert docker.images.builds == 0


async def test_an_empty_registry_never_pulls(pin: Callable[..., str]) -> None:
    docker: Any = Docker()
    tag = pin("toolbox")
    docker.images.published.add(by_digest(tag))
    assert await ensure_image(docker, "toolbox", env={"AIMS_IMAGE_REGISTRY": " "}) == tag
    assert docker.images.pulls == []
    assert docker.images.builds == 1


async def test_a_mirror_names_the_pull(pin: Callable[..., str]) -> None:
    docker: Any = Docker()
    tag = pin("toolbox")
    mirror = "mirror.internal:5000/aims"
    docker.images.published.add(by_digest(tag, mirror))
    assert await ensure_image(docker, "toolbox", env={"AIMS_IMAGE_REGISTRY": f"{mirror}/"}) == tag
    assert docker.images.pulls == [by_digest(tag, mirror)]
    assert docker.images.builds == 0


async def test_a_loaded_published_image_is_used_without_a_registry(
    pin: Callable[..., str],
) -> None:
    docker: Any = Docker()
    tag = pin("tracer")
    docker.images.tags.add(by_digest(tag))
    assert await ensure_image(docker, "tracer", env=DEFAULT) == tag
    assert tag in docker.images.tags
    assert docker.images.pulls == []
    assert docker.images.builds == 0


async def test_an_asset_image_already_here_is_left_alone(pin: Callable[..., str]) -> None:
    docker: Any = Docker()
    tag = pin("tracer")
    docker.images.tags.add(tag)
    docker.images.published.add(by_digest(tag))
    assert await ensure_image(docker, "tracer", env=DEFAULT) == tag
    assert docker.images.pulls == []
    assert docker.images.builds == 0


async def test_an_asset_image_already_here_counts_as_used_now(pin: Callable[..., str]) -> None:
    """So another AIMS version on this host keeps it: see `remove_old`."""
    docker: Any = Docker()
    tag = pin("tracer")
    docker.images.tags.add(tag)
    assert await ensure_image(docker, "tracer", env=DEFAULT) == tag
    assert docker.images.tags == {tag, f"{tag}-used"}


async def test_starts_at_once_pull_once(pin: Callable[..., str]) -> None:
    docker: Any = Docker()
    tag = pin("tracer")
    docker.images.published.add(by_digest(tag))
    tags = await asyncio.gather(*(ensure_image(docker, "tracer", env=DEFAULT) for _ in range(3)))
    assert set(tags) == {tag}
    assert len(docker.images.pulls) == 1
    assert docker.images.builds == 0


def test_the_release_names_and_checks_the_helpers_as_a_runner_would(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = importlib.util.spec_from_file_location("helpers", ROOT / "scripts" / "helpers.py")
    assert spec is not None
    assert spec.loader is not None
    helpers = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helpers)
    toolbox, tracer = context("toolbox")[0], context("tracer")[0]
    assert helpers.names() == ["toolbox", "tracer"]

    def check(pins: dict[str, str]) -> list[str]:
        monkeypatch.setattr(helpers, "published", lambda: pins)
        return helpers.check()

    assert check({}) == [f"no pin for {toolbox}", f"no pin for {tracer}"]
    assert check({toolbox: DIGEST, tracer: DIGEST}) == []
    assert check({toolbox: DIGEST, tracer: "latest", "aims-tracer:0": DIGEST}) == [
        "pin for aims-tracer:0, which no helper has",
        f"{tracer} is pinned to 'latest'",
    ]
    out = tmp_path / "ctx.tar.gz"
    monkeypatch.setattr(sys, "argv", ["helpers.py", "context", "tracer", str(out)])
    assert helpers.main() == 0
    assert out.read_bytes() == context("tracer")[1]


# A registry on the daemon's own network: the daemon pulls from 127.0.0.0/8 over plain HTTP,
# and with host networking that address is the daemon's, on Linux and in Docker Desktop's VM.
REGISTRY_IMAGE = (
    "registry:3@sha256:d4032d4cc323c1731c707931ecada07a53076eac38e3b61ae57533f170f2c6c3"
)


@pytest.fixture
async def docker() -> AsyncIterator[aiodocker.Docker]:
    client = aiodocker.Docker()
    try:
        await client.system.info()
    except Exception as e:
        await client.close()
        if os.environ.get("AIMS_REQUIRE_DOCKER"):
            raise
        pytest.skip(f"Docker is not available: {e}")
    try:
        yield client
    finally:
        await client.close()


@pytest.fixture
async def registry_port(docker: aiodocker.Docker) -> AsyncIterator[int]:
    """The port of a registry of the test's own. It listens on a port the kernel picks, which
    it logs, so no other listener can hold it. Its debug server, on :5001 by default, is off,
    so two tests can each run one at once."""
    await ensure_pulled(docker, REGISTRY_IMAGE)
    registry = await docker.containers.run(
        config={
            "Image": REGISTRY_IMAGE,
            "Env": ["REGISTRY_HTTP_ADDR=127.0.0.1:0", "REGISTRY_HTTP_DEBUG_ADDR="],
            "Labels": {
                "aims.managed": "1",
                "aims.host": socket.gethostname(),
                "aims.pid": str(os.getpid()),
            },
            "HostConfig": {"NetworkMode": "host", "AutoRemove": True},
        },
        name=f"aims-test-registry-{uuid.uuid4().hex[:12]}",
    )
    try:
        async with asyncio.timeout(30):
            while True:
                said = "".join(await registry.log(stdout=True, stderr=True))
                if found := re.search(r'msg="listening on 127\.0\.0\.1:(\d+)"', said):
                    break
                await asyncio.sleep(0.05)
        yield int(found[1])
    finally:
        with contextlib.suppress(aiodocker.DockerError):
            await registry.stop()


@pytest.mark.docker
async def test_an_asset_image_comes_from_a_registry_and_is_built_without_one(
    docker: aiodocker.Docker,
    registry_port: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    probe = tmp_path / "assets" / "probe"
    probe.mkdir(parents=True)
    (probe / "Dockerfile").write_text("FROM scratch\nCOPY marker /marker\n")
    (probe / "marker").write_text(uuid.uuid4().hex)
    monkeypatch.setattr(images, "ASSETS", tmp_path / "assets")
    tag = context("probe")[0]
    repo, _, version = tag.rpartition(":")
    source = f"127.0.0.1:{registry_port}/{repo}"
    refs = [f"{source}:{version}", tag]
    pins: dict[str, str] = {tag: "sha256:" + "0" * 64}
    monkeypatch.setattr(images, "published", lambda: pins)
    post = images._post
    builds: list[str] = []

    async def counted(docker: aiodocker.Docker, path: str, params: Any, **kwargs: Any) -> None:
        if path == "build":
            builds.append(params["t"])
        await post(docker, path, params, **kwargs)

    monkeypatch.setattr(images, "_post", counted)

    try:
        closed = {"AIMS_IMAGE_REGISTRY": "127.0.0.1:1"}
        with caplog.at_level(logging.INFO, logger="aims.sandbox"):
            assert await ensure_image(docker, "probe", env=closed) == tag
        assert any(r.getMessage().startswith("cannot use 127.0.0.1:1/") for r in caplog.records)
        assert f"building {tag}, which can take a few minutes" in told(caplog)
        assert builds == [tag]

        await docker.images.tag(tag, source, tag=version)
        await docker.images.push(source, tag=version)
        pushed = (await docker.images.inspect(f"{source}:{version}"))["RepoDigests"]
        (digest,) = [d.partition("@")[2] for d in pushed if d.startswith(f"{source}@")]
        remote = f"{source}@{digest}"
        refs.append(remote)
        for ref in refs:
            with contextlib.suppress(aiodocker.DockerError):
                await docker.images.delete(ref)

        local = {"AIMS_IMAGE_REGISTRY": f"127.0.0.1:{registry_port}"}
        pins[tag] = digest
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="aims.sandbox"):
            assert await ensure_image(docker, "probe", env=local) == tag
        assert builds == [tag]
        image = await docker.images.inspect(tag)
        assert remote in image["RepoDigests"]
        messages = [r.getMessage() for r in caplog.records]
        prefix = local["AIMS_IMAGE_REGISTRY"]
        assert f"pulling {tag} from {prefix}, which can take a few minutes" in told(caplog)
        assert f"{tag} is {remote}" in messages

        for ref in refs:
            with contextlib.suppress(aiodocker.DockerError):
                await docker.images.delete(ref)
        pins[tag] = "sha256:" + "1" * 64
        assert await ensure_image(docker, "probe", env=local) == tag
        assert builds == [tag, tag]
    finally:
        for ref in refs:
            with contextlib.suppress(aiodocker.DockerError):
                await docker.images.delete(ref, force=True)


@pytest.mark.docker
async def test_an_old_pulled_asset_image_goes_with_its_registry_reference(
    docker: aiodocker.Docker,
    registry_port: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = tmp_path / "assets" / "probe"
    probe.mkdir(parents=True)
    (probe / "Dockerfile").write_text("FROM scratch\nCOPY marker /marker\n")
    (probe / "marker").write_text(uuid.uuid4().hex)
    monkeypatch.setattr(images, "ASSETS", tmp_path / "assets")
    monkeypatch.setattr(images, "MIN_AGE_S", 0)
    tag = await ensure_image(docker, "probe", env={"AIMS_IMAGE_REGISTRY": ""})
    repo, _, version = tag.rpartition(":")
    source = f"127.0.0.1:{registry_port}/{repo}"
    refs = [tag, f"{source}:{version}"]

    try:
        await docker.images.tag(tag, source, tag=version)
        await docker.images.push(source, tag=version)
        pushed = (await docker.images.inspect(f"{source}:{version}"))["RepoDigests"]
        (digest,) = [d.partition("@")[2] for d in pushed if d.startswith(f"{source}@")]
        remote = f"{source}@{digest}"
        refs.append(remote)
        for ref in refs:
            with contextlib.suppress(aiodocker.DockerError):
                await docker.images.delete(ref)
        assert await images._pull(docker, remote, tag)
        assert remote in (await docker.images.inspect(tag))["RepoDigests"]

        (probe / "marker").write_text(uuid.uuid4().hex)
        only(monkeypatch, docker, tag, remote)
        await images.remove_old(docker)
        assert await present(docker, tag, remote) == {tag, remote}
        monkeypatch.setattr(images, "ASSET_KEEP_DAYS", 0)
        await images.remove_old(docker)
        for ref in (tag, remote):
            with pytest.raises(aiodocker.DockerError) as e:
                await docker.images.inspect(ref)
            assert e.value.status == 404
    finally:
        for ref in refs:
            with contextlib.suppress(aiodocker.DockerError):
                await docker.images.delete(ref, force=True)


def scenario_context() -> bytes:
    """The build context of a tiny image that no other test builds."""
    return dockerfile_context("FROM scratch\nCOPY marker /marker\n", uuid.uuid4().hex)


def dockerfile_context(dockerfile: str, marker: str | None = None) -> bytes:
    """A tar build context of `dockerfile`, and of a file `marker` when given."""
    files = [("Dockerfile", dockerfile.encode())]
    if marker is not None:
        files.append(("marker", marker.encode()))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture
async def env_repo(docker: aiodocker.Docker, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """A scenario image repository of the test's own, so pruning leaves every other scenario
    image on this host alone. Its images go at the end."""
    repo = f"aims-env-test-{uuid.uuid4().hex[:12]}"
    monkeypatch.setattr(images, "ENV_REPO", repo)
    try:
        yield repo
    finally:
        for image in await docker.images.list(filters={"reference": [repo]}):
            for ref in image.get("RepoTags") or []:
                with contextlib.suppress(aiodocker.DockerError):
                    await docker.images.delete(ref, force=True)


def days_later(monkeypatch: pytest.MonkeyPatch, days: float) -> None:
    """Move the clock that image pruning reads `days` ahead."""

    class Later(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return super().now(tz) + timedelta(days=days)

    monkeypatch.setattr(images, "datetime", Later)


async def until(test: Callable[[], Awaitable[bool]], within: float) -> None:
    """Return once `test` holds; TimeoutError after `within` seconds."""
    async with asyncio.timeout(within):
        while not await test():  # noqa: ASYNC110
            await asyncio.sleep(0.05)


async def present(docker: aiodocker.Docker, *refs: str) -> set[str]:
    found = set()
    for ref in refs:
        with contextlib.suppress(aiodocker.DockerError):
            await docker.images.inspect(ref)
            found.add(ref)
    return found


def only(monkeypatch: pytest.MonkeyPatch, docker: aiodocker.Docker, *refs: str) -> None:
    """Show `remove_old` only the images that carry one of `refs`, the test's own. The other
    images on this daemon are other checkouts' and other tests', which the test's loosened ages
    must not reach."""
    listing = docker.images.list

    async def mine(**kwargs: Any) -> list[dict[str, Any]]:
        return [
            image
            for image in await listing(**kwargs)
            if {*(image.get("RepoTags") or []), *(image.get("RepoDigests") or [])} & {*refs}
        ]

    monkeypatch.setattr(docker.images, "list", mine)


@pytest.mark.docker
async def test_a_scenario_image_goes_30_days_after_its_last_use_unless_a_container_uses_it(
    docker: aiodocker.Docker, env_repo: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = await ensure_built(docker, scenario_context())
    used = await ensure_built(docker, scenario_context())
    assert old.startswith(f"{env_repo}:")
    holder = await docker.containers.create(
        config={"Image": used, "Cmd": ["/marker"], "Labels": {"aims.test": "images"}}
    )
    only(monkeypatch, docker, old, used)
    try:
        await images.remove_old(docker)
        assert await present(docker, old, used) == {old, used}
        days_later(monkeypatch, 31)
        assert await images.remove_old(docker, dry_run=True) == [old]
        await images.remove_old(docker)
        assert await present(docker, old, used) == {used}
    finally:
        with contextlib.suppress(aiodocker.DockerError):
            await holder.delete(force=True)


@pytest.mark.docker
async def test_an_image_a_second_build_of_its_tag_untagged_goes_unless_used(
    docker: aiodocker.Docker, env_repo: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What two builds of one tag at once leave. A dry run, as other images on this daemon are
    not this test's to remove."""
    tag = f"{env_repo}:{uuid.uuid4().hex[:16]}"
    made = []
    try:
        for _ in range(2):
            await docker.images.build(
                fileobj=io.BytesIO(gzip.compress(scenario_context())),
                encoding="gzip",
                tag=tag,
                labels={"aims.managed": "1"},
            )
            made.append((await docker.images.inspect(tag))["Id"])
        first = made[0]
        found = await docker.images.inspect(first)
        assert not found["RepoTags"]
        assert not found["RepoDigests"]
        monkeypatch.setattr(images, "MIN_AGE_S", 0)
        holder = await docker.containers.create(
            config={"Image": first, "Cmd": ["/marker"], "Labels": {"aims.test": "images"}}
        )
        try:
            assert first not in await images.remove_old(docker, dry_run=True)
        finally:
            await holder.delete(force=True)
        assert first in await images.remove_old(docker, dry_run=True)
        assert made[1] not in await images.remove_old(docker, dry_run=True)
    finally:
        for image in made:
            with contextlib.suppress(aiodocker.DockerError):
                await docker.images.delete(image, force=True)


@pytest.mark.docker
async def test_a_reused_scenario_image_counts_as_used_now(
    docker: aiodocker.Docker, env_repo: str
) -> None:
    context = scenario_context()
    tag = await ensure_built(docker, context)

    async def tagged() -> datetime:
        found = await docker.images.inspect(tag)
        return datetime.fromisoformat(found["Metadata"]["LastTagTime"])

    built = await tagged()
    assert await ensure_built(docker, context) == tag
    used = await tagged()
    assert used > built
    assert await ensure_built(docker, context) == tag
    assert await tagged() > used
    assert await present(docker, tag, f"{tag}-used") == {tag, f"{tag}-used"}


@pytest.mark.docker
async def test_a_cancelled_build_stops_the_daemons_build(
    docker: aiodocker.Docker, env_repo: str
) -> None:
    """A cancel stops the build's step at once, leaves no step container and no tag, and a
    retry at once is the only build of the tag that runs."""
    base = await ensure_image(docker, "toolbox")
    nonce = uuid.uuid4().hex
    context = dockerfile_context(
        f"FROM {base}\nRUN echo {nonce} > /a\nRUN sleep 6 && echo {nonce} > /b\n"
    )
    tag = images.built_tag(context)

    async def steps(**filters: Any) -> list[str]:
        """The `sleep` step containers of this context's builds."""
        found = await docker.containers.list(**filters)
        return [c.id for c in found if nonce in c["Command"] and "sleep" in c["Command"]]

    async def running() -> bool:
        return bool(await steps())

    async def gone() -> bool:
        return not await steps(all=True)

    async def idle() -> bool:
        return not await steps()

    most = 0

    async def watch() -> None:
        nonlocal most
        while True:
            most = max(most, len(await steps()))
            await asyncio.sleep(0.05)

    watcher = asyncio.create_task(watch())
    task = asyncio.create_task(ensure_built(docker, context))
    try:
        await until(running, 60)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await until(gone, 3)
        assert await present(docker, tag) == set()
        assert await ensure_built(docker, context) == tag
        assert most == 1
        assert await gone()
    finally:
        watcher.cancel()
        task.cancel()
        # A build the cancel did not stop ends before the images go.
        with contextlib.suppress(TimeoutError):
            await until(idle, 10)


@pytest.mark.docker
async def test_a_failed_build_leaves_no_step_container(
    docker: aiodocker.Docker, env_repo: str
) -> None:
    base = await ensure_image(docker, "toolbox")
    nonce = uuid.uuid4().hex
    with pytest.raises(aiodocker.DockerError):
        await ensure_built(docker, dockerfile_context(f"FROM {base}\nRUN echo {nonce} && exit 3\n"))
    left = [c for c in await docker.containers.list(all=True) if nonce in c["Command"]]
    for c in left:
        await c.delete(force=True)
    assert left == []


@pytest.mark.docker
async def test_a_dry_run_of_images_prune_lists_a_stale_scenario_image_and_keeps_it(
    docker: aiodocker.Docker, env_repo: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tag = await ensure_built(docker, scenario_context())
    monkeypatch.setattr(images, "MIN_AGE_S", 0)
    args = ["images", "prune", "--days", "0", "--dry-run"]
    out = await asyncio.to_thread(CliRunner().invoke, app, args)
    assert out.exit_code == 0, out.output
    assert f"would remove {tag}\n" in out.stdout
    assert await present(docker, tag) == {tag}


class NoDocker:
    async def close(self) -> None:
        pass


def test_images_prune_takes_its_days_from_the_flag_else_the_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[float, bool]] = []

    async def remove_old(docker: Any, keep_days: float, *, dry_run: bool) -> list[str]:
        calls.append((keep_days, dry_run))
        if keep_days > 100:
            raise aiodocker.DockerError(900, "Cannot connect to Docker Engine")
        return ["aims-env:0123456789abcdef"] if keep_days < 10 else []

    monkeypatch.setattr(execs, "docker_client", lambda url=None: NoDocker())
    monkeypatch.setattr(images, "remove_old", remove_old)
    project = tmp_path / "aims.toml"
    project.write_text("[images]\nkeep_days = 7\n")
    runner = CliRunner()

    def prune(*args: str) -> tuple[int, str]:
        out = runner.invoke(app, ["images", "prune", "--config", str(project), *args])
        return out.exit_code, out.output

    assert prune() == (0, "removed aims-env:0123456789abcdef\n")
    assert prune("--days", "40", "--dry-run") == (0, "nothing to remove\n")
    code, said = prune("--days", "400")
    assert code == 1
    assert "error: cannot prune images: " in said
    assert calls == [(7.0, False), (40.0, True), (400.0, False)]
