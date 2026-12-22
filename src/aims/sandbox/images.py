import asyncio
import contextlib
import fcntl
import gzip
import hashlib
import io
import json
import logging
import os
import stat
import tarfile
import tempfile
import time
from collections.abc import AsyncGenerator, Mapping
from datetime import UTC, datetime
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path

import aiodocker
from aiodocker.jsonstream import json_stream_list

from aims.sandbox.execs import streamed

log = logging.getLogger("aims.sandbox")

ASSETS = files("aims.sandbox") / "assets"
# Written by the release: each published asset image tag and the digest it was pushed as.
PUBLISHED = files("aims.sandbox") / "published.json"

REGISTRY = "ghcr.io/kaumnen"
# What a pull of each asset image downloads, on amd64 and arm64 alike. docs/deploy.md has the sum.
DOWNLOAD_MB = {"aims-toolbox": 2, "aims-tracer": 125}
# Ends the line that says a build or a pull of unknown size starts.
SLOW = "which can take a few minutes"
# The images `ensure_pulled` pulls now. The sandboxes of a run start together and name one once.
_pulling: set[str] = set()
# aiodocker's status when it cannot reach the Docker daemon at all
DAEMON_DOWN = 900
# Like kubelet's minimum image age: an image just tagged here is about to be used.
MIN_AGE_S = 120
# Scenario images no container uses go this many days after their last use.
KEEP_DAYS = 30.0
# Asset images of other AIMS versions go this many days after their last use: another checkout
# or install of AIMS on this host may still use them.
ASSET_KEEP_DAYS = 1.0
# Docker's LastTagTime of an image never tagged here, such as one `docker load` made
NEVER = datetime(1, 1, 1, tzinfo=UTC)
# How long a build lock waits for a lock file it may not read to become readable: another
# user makes the file, then sets its mode.
UNREADABLE_S = 1.0
# Build lock files no one holds go this many seconds after they were made. A tag is mostly
# built soon after its file is made, so this keeps the files that a waiter of an AIMS version
# that never removed one, and so never checks for that, is likely to have open.
LOCK_KEEP_S = 86400.0


class LockError(Exception):
    """A build lock file this user cannot open or lock."""


def registry(env: Mapping[str, str] = os.environ) -> str:
    """Where the published asset images live: `$AIMS_IMAGE_REGISTRY`, else GHCR. Empty means
    never pull, always build here."""
    return env.get("AIMS_IMAGE_REGISTRY", REGISTRY).strip().rstrip("/")


def published() -> dict[str, str]:
    """The digest each asset image tag was published as, by tag; empty outside a release."""
    try:
        return json.loads(PUBLISHED.read_text())
    except FileNotFoundError:
        return {}


def context(name: str) -> tuple[str, bytes]:
    """The image tag for asset dir `name`, named by a hash of its files, and its gzipped tar."""
    entries = sorted(_walk(ASSETS / name, ""))
    digest = hashlib.sha256()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for path, data in entries:
            digest.update(path.encode() + b"\0" + hashlib.sha256(data).digest())
            info = tarfile.TarInfo(path)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return f"aims-{name}:{digest.hexdigest()[:12]}", gzip.compress(buf.getvalue(), mtime=0)


def _walk(node: Traversable, prefix: str) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    for child in node.iterdir():
        path = f"{prefix}{child.name}"
        if child.is_dir():
            out.extend(_walk(child, f"{path}/"))
        elif not child.name.startswith("."):
            out.append((path, child.read_bytes()))
    return out


async def ensure_image(
    docker: aiodocker.Docker, name: str, env: Mapping[str, str] = os.environ
) -> str:
    """The local tag of asset image `name`: an image with the same content hash, else the one
    this release published for that hash, pulled by digest, else a fresh build. An image that
    exists counts as used now."""
    tag, data = context(name)
    if await _exists(docker, tag) and await _touch(docker, tag):
        return tag
    prefix = registry(env)
    digest = published().get(tag)
    remote = f"{prefix}/{tag.partition(':')[0]}@{digest}" if prefix and digest else None
    return await _build(docker, tag, data, remote=remote)


async def remove_old(
    docker: aiodocker.Docker, keep_days: float = KEEP_DAYS, *, dry_run: bool = False
) -> list[str]:
    """Remove the images no container uses that AIMS needs no more: the asset images of other
    AIMS versions last used more than ASSET_KEEP_DAYS ago, the scenario images last used more
    than `keep_days` ago, and the images with no tag and no digest that a cut build or a second
    build of a tag left. An asset image that carries a current tag under any registry or
    namespace stays. Returns the references removed, or with `dry_run` those it would
    remove."""
    current = {context(node.name)[0] for node in ASSETS.iterdir() if node.is_dir()}
    repos = {tag.partition(":")[0] for tag in current}
    used = {c["ImageID"] for c in await docker.containers.list(all=True)}
    removed: list[str] = []
    for image in await docker.images.list(filters={"label": ["aims.managed=1"]}):
        if image["Id"] in used:
            continue
        tags = image.get("RepoTags") or []
        assets = [r for r in (*tags, *(image.get("RepoDigests") or [])) if _repo(r) in repos]
        scenario = [t for t in tags if _repo(t) == ENV_REPO]
        if assets and not current.intersection(_name(t) for t in tags):
            if await _used_within(docker, image["Id"], ASSET_KEEP_DAYS * 86400):
                continue
            hours = ASSET_KEEP_DAYS * 24
            refs, why = assets, f"left by another AIMS version, unused for {hours:g} hours"
        elif scenario:
            if await _used_within(docker, image["Id"], keep_days * 86400):
                continue
            refs, why = scenario, f"unused for {keep_days:g} days"
        elif not tags and not image.get("RepoDigests"):
            # Nothing can name it, so only a process that read its tag before the tag went
            # can still use it. On Docker's containerd image store LastTagTime is when the tag
            # went. An image never tagged, such as a build's own before its tag, stays.
            if await _used_within(docker, image["Id"], MIN_AGE_S):
                continue
            refs, why = [image["Id"]], "untagged"
        else:
            continue
        if dry_run:
            removed += refs
            continue
        log.info("removing %s, %s", " ".join(refs), why)
        for ref in refs:
            try:
                await docker.images.delete(ref)
            except aiodocker.DockerError:
                continue
            removed.append(ref)
    return removed


async def _tagged(docker: aiodocker.Docker, image: str) -> datetime | None:
    """When `image` was last tagged here, NEVER if it never was; None when Docker cannot tell."""
    try:
        tagged = (await docker.images.inspect(image))["Metadata"]["LastTagTime"]
        return datetime.fromisoformat(tagged)
    except aiodocker.DockerError, KeyError, TypeError, ValueError:
        return None


async def _used_within(docker: aiodocker.Docker, image: str, seconds: float) -> bool:
    """Whether `image` was built, used or untagged here in the last `seconds`, or in the last
    MIN_AGE_S. True when Docker cannot tell or it was never tagged, as for an image loaded and
    not used since."""
    tagged = await _tagged(docker, image)
    if tagged is None or tagged == NEVER:
        return True
    return (datetime.now(UTC) - tagged).total_seconds() < max(seconds, MIN_AGE_S)


def _repo(ref: str) -> str:
    """The repository of an image reference without its registry: `aims-tracer` for
    `ghcr.io/kaumnen/aims-tracer@sha256:...`."""
    return _name(ref.partition("@")[0]).partition(":")[0]


def _name(tag: str) -> str:
    """A tag without its registry and namespace: `aims-tracer:0dffb7782a3b` for
    `localhost:5000/keep/aims-tracer:0dffb7782a3b`."""
    return tag.rsplit("/", 1)[-1]


async def _exists(docker: aiodocker.Docker, tag: str) -> bool:
    try:
        await docker.images.inspect(tag)
    except aiodocker.DockerError as e:
        if e.status != 404:
            raise
        return False
    return True


async def _build(
    docker: aiodocker.Docker,
    tag: str,
    data: bytes,
    *,
    dockerfile: str = "Dockerfile",
    remote: str | None = None,
) -> str:
    """Build `tag` from the gzipped tar build context `data` unless it exists or the image
    `remote` can stand in for it, one build of a tag at a time on this host: on Docker's
    containerd image store a second build of a tag deletes the image the first one made. A
    cancel stops Docker's build before the lock goes. A build that fails or is cut leaves no
    step container. A build whose progress ends with no image, as when the daemon drops the
    connection, raises."""
    if await _exists(docker, tag):
        return tag
    async with _host_lock(tag):
        if await _exists(docker, tag):
            return tag
        if remote is not None and await _pull(docker, remote, tag):
            return tag
        # a warning, so it shows at the default level: a first build or pull takes long
        log.warning("building %s, %s", tag, SLOW)
        params = {
            "t": tag,
            "dockerfile": dockerfile,
            "labels": json.dumps({"aims.managed": "1"}),
            "forcerm": "1",
        }
        headers = {"Content-Type": "application/x-tar", "Content-Encoding": "gzip"}
        await _post(docker, "build", params, data=data, headers=headers)
        if not await _exists(docker, tag):
            raise aiodocker.DockerStreamError(f"the build of {tag} ended with no image")
    return tag


async def _post(
    docker: aiodocker.Docker,
    path: str,
    params: dict[str, str],
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> None:
    """Make the Docker call `path`, a build or a pull, and read its progress to the end; an
    error in the progress raises, as a DockerError also when the daemon cuts the progress
    midway. A cancel or an error closes the call's connection, which makes Docker stop the
    work. aiodocker's own build and pull keep it open, so Docker goes on to the end."""
    with streamed(f"the {path} progress"):
        # aiodocker has no public call that closes it, so this uses its private one.
        async with docker._query(
            path, "POST", params=params, data=data, headers=headers, timeout=None
        ) as response:
            try:
                await json_stream_list(response)
            finally:
                response.close()


async def _pull(docker: aiodocker.Docker, remote: str, tag: str) -> bool:
    """Tag the image `remote` (`repo@digest`) as `tag`, pulling it unless it is here already
    (`docker load`). False when it cannot be had."""
    repo, _, version = tag.rpartition(":")
    source, _, digest = remote.partition("@")
    size = DOWNLOAD_MB.get(repo)
    try:
        if not await _exists(docker, remote):
            takes = SLOW if size is None else f"about {size} MB"
            log.warning("pulling %s from %s, %s", tag, source.rpartition("/")[0], takes)
            await _post(docker, "images/create", {"fromImage": source, "tag": digest})
        await docker.images.tag(remote, repo, tag=version)
    except aiodocker.DockerError as e:
        if e.status == DAEMON_DOWN:
            raise
        level = logging.INFO if e.status == 404 else logging.WARNING
        log.log(level, "cannot use %s, building it here: %s", remote, e.message.partition("\n")[0])
        return False
    log.info("%s is %s", tag, remote)
    return True


def _lock_path(tag: str) -> Path:
    name = tag.replace(":", "-").replace("/", "-")
    return Path(tempfile.gettempdir()) / f"aims-build-{name}.lock"


@contextlib.asynccontextmanager
async def _host_lock(tag: str, poll: float = 0.2) -> AsyncGenerator[None]:
    """Hold the build lock of `tag` on this host. Its file goes with the lock, unless another
    user made it in a sticky folder such as /tmp. A file that cannot be used, such as one
    another user left that this user may not read, raises LockError."""
    path = _lock_path(tag)
    try:
        fd = await _lock(path, poll)
    except OSError as e:
        raise LockError(
            f"cannot use the build lock file {path}: {e.strerror or e} (its owner or root can"
            " remove it, or set TMPDIR to another folder)"
        ) from e
    try:
        yield
    finally:
        # Only a holder removes the file, so the path still names this one.
        with contextlib.suppress(OSError):
            os.unlink(path)
        os.close(fd)


async def _lock(path: Path, poll: float) -> int:
    """An fd of the file `path`, made if it is not there, that holds its lock. A waiter whose
    file the holder removed meanwhile locks the file at `path` now instead, so no two hold
    the lock at once."""
    while True:
        fd = await _open(path, poll)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(poll)
            with contextlib.suppress(FileNotFoundError):
                if os.path.samestat(os.fstat(fd), os.stat(path)):
                    return fd
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)


async def _open(path: Path, poll: float) -> int:
    """A read-only fd of the lock file `path`, which a lock needs no more than, made readable
    by every user if it is not there. A file that is there opens without O_CREAT: Linux's
    fs.protected_regular refuses that of another user's file in a sticky folder such as /tmp.
    One this user may not read is tried again for UNREADABLE_S, as another user's new file is
    until its maker sets its mode. It never follows a symlink, nor waits for a writer of a
    FIFO."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    until = time.monotonic() + UNREADABLE_S
    while True:
        try:
            return os.open(path, flags)
        except FileNotFoundError:
            pass
        except PermissionError:
            if time.monotonic() >= until:
                raise
            await asyncio.sleep(poll)
            continue
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        # The umask can take the read bits of others away.
        os.fchmod(fd, 0o644)
        return fd


def remove_old_locks() -> list[Path]:
    """Remove this user's build lock files in the temp folder that no one holds and that were
    made more than LOCK_KEEP_S ago. AIMS 0.2.2 and older never removed one, and a holder that
    is killed leaves one. Each goes under its lock, as a holder's does, so a waiter on it
    locks a new file instead. Returns the files removed."""
    folder = Path(tempfile.gettempdir())
    before = time.time() - LOCK_KEEP_S
    removed = [path for path in folder.glob("aims-build-*.lock") if _remove_lock(path, before)]
    if removed:
        log.info("removed %d build lock files left in %s", len(removed), folder)
    return removed


def _remove_lock(path: Path, before: float) -> bool:
    """Remove the lock file `path` if it is this user's, made before `before`, and no one holds
    it. Anything else at `path`, such as a symlink, is not opened."""
    try:
        if not _stale(os.lstat(path), before):
            return False
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        if not _stale(os.fstat(fd), before):
            return False
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Only a holder removes a lock file, so a file at `path` now that is not this one was
        # made after this one went.
        if not os.path.samestat(os.fstat(fd), os.lstat(path)):
            return False
        os.unlink(path)
    except OSError:
        return False
    finally:
        os.close(fd)
    return True


def _stale(found: os.stat_result, before: float) -> bool:
    return stat.S_ISREG(found.st_mode) and found.st_uid == os.getuid() and found.st_mtime < before


async def ensure_pulled(docker: aiodocker.Docker, image: str) -> dict:
    try:
        return await docker.images.inspect(image)
    except aiodocker.DockerError as e:
        if e.status != 404:
            raise
    name, tag = image, "latest"
    if "@" in image:
        name, tag = image.split("@", 1)
    elif ":" in image.rsplit("/", 1)[-1]:
        name, tag = image.rsplit(":", 1)
    first = image not in _pulling
    if first:
        _pulling.add(image)
        log.warning("pulling %s, %s", image, SLOW)
    try:
        await _post(docker, "images/create", {"fromImage": name, "tag": tag})
    finally:
        if first:
            _pulling.discard(image)
    return await docker.images.inspect(image)


ENV_REPO = "aims-env"


def built_tag(context: bytes, dockerfile: str = "Dockerfile") -> str:
    """The tag of the image built from the tar build context `context`."""
    digest = hashlib.sha256(context + b"\0" + dockerfile.encode()).hexdigest()
    return f"{ENV_REPO}:{digest[:16]}"


async def ensure_built(
    docker: aiodocker.Docker, context: bytes, dockerfile: str = "Dockerfile"
) -> str:
    """Build the tar build context `context` unless an image built from the same bytes exists.
    An image that exists counts as used now."""
    tag = built_tag(context, dockerfile)
    if await _exists(docker, tag) and await _touch(docker, tag):
        return tag
    return await _build(docker, tag, gzip.compress(context, mtime=0), dockerfile=dockerfile)


async def _touch(docker: aiodocker.Docker, tag: str) -> bool:
    """Count the image `tag`, a scenario or asset image, as used now. Docker's containerd image
    store moves LastTagTime only when an image gets a new name, so this drops and remakes a
    second name, `<tag>-used`, which `remove_old` removes with `tag`. False when `tag` is
    gone."""
    repo, _, version = tag.rpartition(":")
    with contextlib.suppress(aiodocker.DockerError):
        await docker.images.delete(f"{tag}-used")
    try:
        await docker.images.tag(tag, repo, tag=f"{version}-used")
    except aiodocker.DockerError as e:
        if e.status == DAEMON_DOWN:
            raise
        return False
    return True
