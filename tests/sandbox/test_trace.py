import asyncio
import gc
import json
import logging
from types import SimpleNamespace
from typing import Any, cast

import aiodocker
import pytest

from aims.events import MAX_INT
from aims.sandbox import execs as execs_module
from aims.sandbox import tracer as tracer_module
from aims.sandbox.base import (
    Cache,
    Capture,
    Close,
    Denied,
    Exec,
    Exit,
    Fd,
    File,
    Fork,
    Ipc,
    Listen,
    Look,
    LookSkip,
    Lost,
    Mem,
    Net,
    Ns,
    Oom,
    Output,
    Ptrace,
    Setattr,
    Signal,
    Stamp,
    Sync,
    Xattr,
)
from aims.sandbox.trace import (
    ARGV_CAP,
    DEPTH,
    FORGET_US,
    LATE_US,
    STRLEN,
    SYSCALLS,
    UNGROUPED,
    ArgvChunk,
    Bprm,
    Context,
    Deeper,
    Delete,
    Dropped,
    EnvChunk,
    Gap,
    Garbled,
    HelperError,
    Identity,
    Link,
    Mkdir,
    Mounts,
    Named,
    Note,
    RawCache,
    RawClose,
    RawDenied,
    RawExec,
    RawFifo,
    RawLook,
    RawMmap,
    RawSetattr,
    RawSync,
    RawXattr,
    Ready,
    Refused,
    RefusedChown,
    RefusedNode,
    RefusedXattr,
    Rename,
    Sequence,
    Symlink,
    Tick,
    Walk,
    namespaces,
    parse,
    split_argv,
)
from aims.sandbox.trace import (
    PIPEFS_MAGIC as PIPEFS,
)
from aims.sandbox.tracer import (
    ATTACH_FAILED,
    OWN_GAP,
    TRACERS_PER_HOST,
    UNHANDLED,
    UNKNOWN,
    Probe,
    Tracer,
    crowd,
    parse_counts,
    parse_preemption,
    parse_probes,
    parse_skips,
    skip_reason,
)

MOUNTINFO = """\
161 93 0:64 / / ro,relatime - overlay overlay rw,lowerdir=/x
171 161 0:84 / /tmp rw,nosuid,nodev - tmpfs tmpfs rw
172 161 254:1 /docker/volumes/aims-r-a1-work/_data /work rw,relatime - ext4 /dev/vda1 rw
173 161 254:1 /docker/volumes/aims-r-shared/_data /shared rw,relatime - ext4 /dev/vda1 rw
174 161 254:1 /docker/containers/abc/resolv.conf /etc/resolv.conf ro - ext4 /dev/vda1 rw
175 161 254:1 /docker/volumes/odd/_data /with\\040space rw - ext4 /dev/vda1 rw
"""
VDA1 = (254 << 20) | 1
TMP = 84


def hx(data: bytes) -> str:
    return "".join(f"\\x{b:02x}" for b in data)


CG = 512
AT = Stamp(5000, 0, 1, CG)
PARSED = Stamp(5, 0, 1, CG)


def line(text: str, at: Stamp = AT) -> str:
    tag, rest = text.split(" ", 1)
    head = f"{tag} {at.ts} {at.cpu} {at.seq}" + ("" if tag in UNGROUPED else f" {at.cgroup}")
    return json.dumps({"type": "printf", "data": f"{head} {rest}\n"})


class Feed:
    """Lines from one cpu with consecutive sequence numbers in their stream: cgroup `CG`, or the
    tracer's own for R and Q."""

    def __init__(self, tracer: Tracer, cpu: int = 0, cgroup: int = CG) -> None:
        self.tracer, self.cpu, self.cgroup, self.seq, self.own = tracer, cpu, cgroup, 0, 0

    def __call__(self, text: str) -> Stamp:
        if text.split(" ", 1)[0] in UNGROUPED:
            self.own += 1
            seq, cgroup, ts = self.own, 0, max(self.seq, 1)
        else:
            self.seq += 1
            seq, cgroup, ts = self.seq, self.cgroup, self.seq
        self.tracer._handle(line(text, Stamp(ts * 10_000, self.cpu, seq, cgroup)))
        return Stamp(ts * 10, self.cpu, seq, cgroup)


def claim(tracer: Tracer, pidns: int, cgroup: int = CG) -> None:
    """Tie `cgroup` to the sandbox of `pidns`, as the runtime's first exec in it does."""
    tracer._claim(cgroup, pidns)


def walk(*names: str) -> tuple[int, str]:
    """The depth and the `/`-joined names bpftrace prints for a dentry walk."""
    names = names[:DEPTH]
    return len(names), "/".join([*names, *["/"] * (DEPTH - len(names))])


def hexwalk(*names: str) -> tuple[int, str]:
    """The depth and the `/`-joined hex names bpftrace prints for a walk of a lookup directory."""
    names = names[:DEPTH]
    return len(names), "/".join(hx(n.encode()) for n in [*names, *["/"] * (DEPTH - len(names))])


# The walk printed with -1 as the depth, which the parser never reads.
NOWALK = hexwalk("work")[1]


def unlink(pid: int, dev: int, *names: str) -> str:
    depth, text = walk(*names)
    return f"U {pid} {dev} {depth} {text}"


def late_tick(tracer: Tracer, ts_us: int) -> None:
    """A heartbeat from an idle cpu at `ts_us`, so held and missing records ripen."""
    tracer._handle(json.dumps({"type": "printf", "data": f"Q {ts_us * 1000} 7 1\n"}))


def release(pid: int, size: int, dev: int, *names: str) -> str:
    depth, text = walk(*names)
    return f"Z {pid} {size} {dev} {depth} {text}"


def rename(pid: int, devs: tuple[int, int], old: tuple[str, ...], new: tuple[str, ...]) -> str:
    (old_depth, old_text), (new_depth, new_text) = walk(*old), walk(*new)
    return f"N {pid} {devs[0]} {devs[1]} {old_depth} {new_depth} {old_text}/{new_text}"


def test_parse_exec_splits_argv_exactly() -> None:
    argv = b"sh\0-c\0echo 'a b' \\x00 \"q\"\0"
    item = parse(line(f"E 10 1 1 1000 99 5 {len(argv)} {hx(argv)}"))
    assert item == RawExec(10, 1, True, 1000, 99, 5, len(argv), argv, at=PARSED)
    assert split_argv(argv) == ("sh", "-c", "echo 'a b' \\x00 \"q\"")


def test_parse_argv_chunk() -> None:
    item = parse(line(f"i 10 380 {hx(b'tail\0')}"))
    assert item == ArgvChunk(10, 380, b"tail\0", at=PARSED)


def test_parse_reads_the_header() -> None:
    wire = Stamp(9_007_199_254_740_993_123, 7, 123456789012, 2**64 - 1)
    parsed = Stamp(9_007_199_254_740_993, 7, 123456789012, 2**64 - 1)
    assert parse(line("F 10 11 2", wire)) == Fork(10, 11, 2, at=parsed)
    own = Stamp(5, 0, 1)
    ready = parse(line("R 0 1793054641268664792", AT))
    assert ready == Ready(0, 5, 1793054641268664, own)
    assert parse(json.dumps({"type": "printf", "data": "Q 5000 0 1\n"})) == Tick(own)


def test_parse_exec_context() -> None:
    char, pipe = 0o020666, 0o010600
    _, names = walk("sub", "_data", "aims-r-a1-work", "volumes", "docker")
    body = f"V 10 7 {char} 999 8 {pipe} {PIPEFS} 9 {pipe} {PIPEFS} {VDA1} 5 {names}"
    item = parse(line(body))
    assert isinstance(item, Context)
    assert item.fds == (Fd(7, "char"), Fd(8, "pipe"), Fd(9, "pipe"))
    assert item.cwd.names[:5] == (b"sub", b"_data", b"aims-r-a1-work", b"volumes", b"docker")
    fifo = parse(line(f"V 10 7 {char} 0 8 {pipe} 61267 9 {pipe} 61267 {VDA1} 5 {names}"))
    assert isinstance(fifo, Context)
    assert fifo.fds[1] == Fd(8, "fifo")


def test_parse_env_chunk() -> None:
    env = b"A=1\0LD_PRELOAD=/x\0"
    item = parse(line(f"G 10 300 512 {hx(env)}"))
    assert item == EnvChunk(10, 300, 512, env, at=PARSED)


def test_parse_output() -> None:
    first = parse(line(f"T 10 4242 {PIPEFS} 20 {hx(b'hello')}"))
    assert first == Output(10, 4242, 20, PIPEFS, b"hello", at=PARSED)
    more = parse(line(f"T 10 4242 {PIPEFS} 8 "))
    assert more == Output(10, 4242, 8, PIPEFS, None, at=PARSED)


def test_parse_simple_lines() -> None:
    assert parse(line("F 10 11 2")) == Fork(10, 11, 2, at=PARSED)
    assert parse(line("B 10 /usr/bin/my tool")) == Bprm(10, "/usr/bin/my tool", at=PARSED)
    assert parse(line("X 10 3 0")) == Exit(10, 3, None, at=PARSED)
    assert parse(line("X 10 0 9")) == Exit(10, None, 9, at=PARSED)
    assert parse(line("O 10")) == Oom(10, at=PARSED)
    assert parse(line("W 10 /work/a b.txt")) == File(10, "write", "/work/a b.txt", at=PARSED)
    assert parse(line("A 10 /work/x")) == File(10, "read", "/work/x", at=PARSED)
    assert parse(line(f"P 10 13 64 -1 {NOWALK} /etc/shadow")) == Refused(
        10, "denied", 13, Named("/etc/shadow", None), at=PARSED
    )
    assert parse(line("D 10 97 1")) == RawDenied(10, 97, 1, at=PARSED)
    assert parse(line("C 10 c 4 169.254.169.254 80")) == Net(
        10, "connect", "inet", "169.254.169.254", 80, at=PARSED
    )
    assert parse(line("C 10 s 6 ::1 53")) == Net(10, "sendto", "inet6", "::1", 53, at=PARSED)


def test_parse_refused_calls() -> None:
    etc = Walk(64, (b"etc", b"/"))
    depth, text = hexwalk("etc")
    assert parse(line(f"P 10 30 64 {depth} {text} pass wd")) == Refused(
        10, "denied", 30, Named("pass wd", etc), at=PARSED
    )
    assert parse(line(f"r 10 u 30 64 {depth} {text} profile")) == Refused(
        10, "delete", 30, Named("profile", etc), at=PARSED
    )
    assert parse(line(f"r 10 d 13 64 -1 {NOWALK} /etc/apt")) == Refused(
        10, "delete", 13, Named("/etc/apt", None), at=PARSED
    )
    assert parse(line(f"r 10 m 1 64 -1 {NOWALK} /etc/d")) == Refused(
        10, "mkdir", 1, Named("/etc/d", None), at=PARSED
    )
    old = hx(b"a b".ljust(380, b"\0"))
    renamed = parse(line(f"r 10 n 30 {old} 64 {depth} 64 -1 {text} {NOWALK} /etc/c d"))
    assert renamed == Refused(
        10, "rename", 30, Named("a b", etc), Named("/etc/c d", None), at=PARSED
    )
    linked = parse(line(f"r 10 l 30 {old} 64 {depth} 64 -1 {text} {NOWALK} /etc/h"))
    assert linked == Refused(10, "link", 30, Named("/etc/h", None), Named("a b", etc), at=PARSED)
    target = hx(b"x" * 380)
    made = parse(line(f"r 10 s 30 {target} 64 -1 64 {depth} {NOWALK} {text} s"))
    assert made == Refused(
        10, "symlink", 30, Named("s", etc), Named("x" * 380, None, True), at=PARSED
    )


def test_parse_refused_setattr() -> None:
    depth, text = walk("profile", "etc")
    profile = Walk(64, (b"profile", b"etc", b"/"))

    def t(kind: str, errno: int, *values: int) -> RawSetattr:
        item = parse(line(f"t 10 {kind} {errno} {' '.join(map(str, values))} 64 {depth} {text}"))
        assert isinstance(item, RawSetattr)
        assert item.walk == profile
        return item

    chmod = t("c", 30, 0o4755, 0o100644, 0, 0, 0)
    assert (chmod.valid, chmod.mode, chmod.errno) == (65, 0o104755, 30)
    truncate = t("t", 13, 7, 0, 0, 0, 0)
    assert (truncate.valid, truncate.size, truncate.errno) == (8, 7, 13)
    touch = t("u", 30, 0, 0, 0, 0, 0)
    assert (touch.valid, touch.atime_us, touch.mtime_us) == (16 | 32 | 64 | 1 << 17, None, None)
    now = (1 << 30) - 1
    assert t("u", 30, 1, 5, now, 6, now).valid == 16 | 32 | 64 | 1 << 17
    dated = t("u", 30, 1, 978307200, (1 << 30) - 2, 978307200, 5000)
    assert dated.valid == 32 | 64 | 256 | 1 << 16
    assert (dated.atime_us, dated.mtime_us, dated.ctime_us) == (None, 978307200000005, None)
    stamped = t("u", 1, 1, 1, 0, 2, now)
    assert stamped.valid == 16 | 32 | 64 | 128 | 1 << 16
    assert (stamped.atime_us, stamped.mtime_us) == (1_000_000, None)


def mkdir(pid: int, dev: int, *names: str) -> str:
    depth, text = walk(*names)
    return f"Y {pid} d {dev} {depth} {text}"


def symlink(pid: int, dev: int, target: bytes, *names: str, length: int | None = None) -> str:
    depth, text = walk(*names)
    size = len(target) if length is None else length
    return f"Y {pid} s {dev} {depth} {size} {hx(target)} {text}"


def link(pid: int, devs: tuple[int, int], old: tuple[str, ...], new: tuple[str, ...]) -> str:
    (old_depth, old_text), (new_depth, new_text) = walk(*old), walk(*new)
    return f"Y {pid} l {devs[0]} {devs[1]} {old_depth} {new_depth} {old_text}/{new_text}"


def test_paths_at_the_string_cap_are_partial() -> None:
    near, cut = "/work/" + "a" * (STRLEN - 8), "/work/" + "a" * (STRLEN - 7)
    assert parse(line(f"W 10 {near}")) == File(10, "write", near, at=PARSED)
    assert parse(line(f"W 10 {cut}")) == File(10, "write", cut, partial=True, at=PARSED)
    assert parse(line("W 10 ")) == File(10, "write", "", partial=True, at=PARSED)
    assert parse(line(f"A 10 {cut}")) == File(10, "read", cut, partial=True, at=PARSED)
    assert parse(line(f"P 10 13 64 -1 {NOWALK} {cut}")) == Refused(
        10, "denied", 13, Named(cut, None, True), at=PARSED
    )
    assert parse(line(f"M 10 x 42 0 {cut}")) == Mem(10, "exec", cut, 42, 0, partial=True, at=PARSED)
    assert Bprm(10, cut, at=PARSED).fields()["path_partial"] is True
    assert Bprm(10, near, at=PARSED).fields()["path_partial"] is False
    whole, full, kept = "a" * (STRLEN - 1), "a" * STRLEN, "a" * (STRLEN - 4)
    s = Walk(VDA1, (b"s", b"/"))
    assert parse(line(symlink(10, VDA1, whole.encode(), "s"))) == Symlink(10, s, whole, at=PARSED)
    assert parse(line(symlink(10, VDA1, full.encode(), "s"))) == Symlink(
        10, s, full, True, at=PARSED
    )
    for length in (STRLEN - 3, STRLEN):
        assert parse(line(symlink(10, VDA1, kept.encode(), "s", length=length))) == Symlink(
            10, s, kept, True, at=PARSED
        )


def test_bytes_bpftrace_escapes_on_x86_are_restored() -> None:
    raw = (
        r'{"type": "printf", "data": "W 5000 0 1 512 10 /a b\uffffffff caf\uffffffc3\uffffffa9\n"}'
    )
    assert parse(raw) == File(10, "write", "/a b\\xff café", at=PARSED)


@pytest.mark.parametrize(
    ("path", "want"),
    [
        ("/work/\uffffff80.py", "/work/\uffffff80.py"),
        (r"/a\\uffffff80", r"/a\uffffff80"),
        (r"/a\\\uffffffc3\uffffffa9", r"/a\é"),
    ],
    ids=["real-uffff", "escaped-backslash", "backslash-then-byte"],
)
def test_only_the_x86_escape_is_restored(path: str, want: str) -> None:
    raw = f'{{"type": "printf", "data": "W 5000 0 1 512 10 {path}\\n"}}'
    assert parse(raw) == File(10, "write", want, at=PARSED)


def test_odd_bytes_never_hide_a_cut_path() -> None:
    odd = "/work/" + "\\xff" * (STRLEN // 4)
    item = parse(line(f"W 10 {odd}"))
    assert isinstance(item, File)
    assert item.partial


def test_parse_ipc_sockets() -> None:
    path = b"/var/run/x.sock\0"
    assert parse(line(f"I 10 b 1 {hx(path)}")) == Ipc(
        10, "bind", "unix", "/var/run/x.sock", at=PARSED
    )
    assert parse(line(f"I 10 c 1 {hx(path)}")) == Ipc(
        10, "connect", "unix", "/var/run/x.sock", at=PARSED
    )
    assert parse(line(f"I 10 s 1 {hx(path)}")) == Ipc(
        10, "sendto", "unix", "/var/run/x.sock", at=PARSED
    )
    abstract = b"\0hidden\0"
    assert parse(line(f"I 10 c 1 {hx(abstract)}")) == Ipc(
        10, "connect", "unix", "@hidden", at=PARSED
    )
    assert parse(line(f"I 10 s 1 {hx(abstract)}")) == Ipc(
        10, "sendto", "unix", "@hidden", at=PARSED
    )
    relative = b"../x.sock\0"
    assert parse(line(f"I 10 b 1 {hx(relative)}")) == Ipc(
        10, "bind", "unix", "../x.sock", partial=True, at=PARSED
    )
    assert parse(line(f"I 10 s 1 {hx(relative)}")) == Ipc(
        10, "sendto", "unix", "../x.sock", partial=True, at=PARSED
    )


def test_parse_ipc_fifo_and_shm() -> None:
    depth, text = walk("f", "_data", "aims-r-a1-work", "volumes", "docker")
    item = parse(line(f"I 10 f 0 {VDA1} {depth} {text}"))
    assert item == RawFifo(
        10,
        Walk(VDA1, (b"f", b"_data", b"aims-r-a1-work", b"volumes", b"docker", b"/")),
        at=PARSED,
    )
    assert parse(line("I 10 g 2 7 4096 384")) == Ipc(
        10, "shmget", "sysv", key=7, size=4096, flags=384, at=PARSED
    )
    assert parse(line("I 10 a 2 9 0")) == Ipc(10, "shmat", "sysv", id=9, flags=0, at=PARSED)


def test_parse_ptrace_and_signal() -> None:
    assert parse(line("K 10 11 16 -1 1")) == Ptrace(
        10, 11, "attach", True, 1, ns_target=1, at=PARSED
    )
    assert parse(line("K 10 11 5 123 4")) == Ptrace(
        10, 11, "pokedata", False, None, ns_target=4, at=PARSED
    )
    assert parse(line("K 10 11 -1 24 4")) == Ptrace(
        10, 11, "process_vm_writev", False, None, ns_target=4, at=PARSED
    )
    assert parse(line("K 10 9 0 0 77")) == Ptrace(10, 9, "traceme", False, None, at=PARSED)
    # -2: the kernel found no process for the pid named; -1: its lookup was not seen.
    assert parse(line("K 10 -2 16 -3 99999")) == Ptrace(
        10, None, "attach", True, 3, ns_target=99999, at=PARSED
    )
    assert parse(line("K 10 -1 -1 -3 99999")) == Ptrace(
        10, None, "process_vm_writev", True, 3, ns_target=99999, at=PARSED
    )
    assert parse(line("K 10 11 -2 6 4")) == Ptrace(
        10, 11, "process_vm_readv", False, None, ns_target=4, at=PARSED
    )
    assert parse(line("K 10 11 -3 5 4")) == Ptrace(
        10, 11, "pidfd_getfd", False, None, ns_target=4, at=PARSED
    )
    # A pidfd that names no process is never looked up, so pidfd_getfd names no pid.
    assert parse(line("K 10 -1 -3 -9 0")) == Ptrace(10, None, "pidfd_getfd", True, 9, at=PARSED)
    assert parse(line("S 10 11 15")) == Signal(10, 11, 15, at=PARSED)


def test_parse_an_open_through_another_processs_proc_link() -> None:
    assert parse(line("o 10 11 4 5 1 77 4480 1346981957 pipe:[77]")) == Ptrace(
        10,
        11,
        "proc_fd",
        ns_target=4,
        fd=5,
        access="read",
        kind="pipe",
        inode=77,
        path="pipe:[77]",
        at=PARSED,
    )
    held = parse(line("o 10 11 4 7 2 9 33188 2035054128 /work/held (deleted)"))
    assert isinstance(held, Ptrace)
    assert (held.access, held.kind, held.path) == ("write", "file", "/work/held (deleted)")
    links = [parse(line(f"o 10 11 4 {k} 33 9 33261 1 /usr/bin/x")) for k in (-1, -2, -3)]
    assert [(p.request, p.fd, p.access) for p in links if isinstance(p, Ptrace)] == [
        ("proc_cwd", None, "exec"),
        ("proc_root", None, "exec"),
        ("proc_exe", None, "exec"),
    ]
    assert isinstance(parse(line("o 10 11 4 -4 1 9 33188 1 /x")), Garbled)
    assert isinstance(parse(line("o 10 11 4 5 1 9")), Garbled)


def test_parse_a_lookup_through_another_processs_proc_link() -> None:
    held = parse(line("o 10 11 4 5 65537 9 33188 2035054128 held"))
    assert held == Ptrace(
        10,
        11,
        "proc_fd",
        ns_target=4,
        fd=5,
        access="stat",
        kind="file",
        inode=9,
        path="held",
        path_partial=True,
        at=PARSED,
    )
    cwd = parse(line("o 10 11 4 -1 65540 8 16877 2035054128 work"))
    assert isinstance(cwd, Ptrace)
    assert (cwd.request, cwd.access, cwd.kind) == ("proc_cwd", "chdir", "dir")
    assert isinstance(parse(line("o 10 11 4 5 65538 9 33188 1 x")), Ptrace)
    # A readlink reads the link itself, so it never comes through one.
    assert isinstance(parse(line("o 10 11 4 5 65539 9 33188 1 x")), Garbled)


def test_parse_lookups() -> None:
    # A found stat or listing comes with the kernel's path, other found lookups with the walk of
    # what they reached, or one name when it is beneath the thread's last directory.
    assert parse(line("j 10 1 /work/a b")) == Look(10, "stat", "/work/a b", at=PARSED)
    assert parse(line("j 10 5 /.aims")) == Look(10, "list", "/.aims", at=PARSED)
    depth, text = walk("held", "work")
    held = Walk(64, (b"held", b"work", b"/"))
    assert parse(line(f"k 10 12 2 64 {depth} 7 0 {text}")) == RawLook(
        10, "access", held, tid=12, dir=(7, 0), at=PARSED
    )
    assert parse(line("k 10 12 3 64 -3 7 1 a b")) == RawLook(
        10, "readlink", Walk(64, (b"a b",)), tid=12, again=True, dir=(7, 1), at=PARSED
    )
    # A missed name is kept as given: an absolute one with no walk, a relative one with the walk
    # of its directory, or none when it is the thread's last.
    assert parse(line("m 10 12 1 2 0 -1 0 0 - /run/.containerenv")) == RawLook(
        10, "stat", None, Named("/run/.containerenv", None), 2, 12, dir=(0, 0), at=PARSED
    )
    work_depth, work = hexwalk("work")
    base = Walk(64, (b"work", b"/"))
    assert parse(line(f"m 10 12 4 13 64 {work_depth} 5 0 {work} sub dir")) == RawLook(
        10, "chdir", None, Named("sub dir", base), 13, 12, dir=(5, 0), at=PARSED
    )
    assert parse(line("m 10 12 2 2 64 -3 5 0 - x")) == RawLook(
        10, "access", None, Named("x", None), 2, 12, True, (5, 0), at=PARSED
    )
    assert parse(line("l 10 4096")) == LookSkip(10, 4096, at=PARSED)


def test_parse_mem_exec_and_mmap() -> None:
    assert parse(line("M 10 x 42 0 /proc/self/fd/3")) == Mem(
        10, "exec", "/proc/self/fd/3", 42, 0, at=PARSED
    )
    depth, text = walk("m", "_data", "aims-r-a1-work", "volumes", "docker")
    item = parse(line(f"M 10 m 43 1 {VDA1} 5 {depth} {text}"))
    assert item == RawMmap(
        10,
        Walk(VDA1, (b"m", b"_data", b"aims-r-a1-work", b"volumes", b"docker", b"/")),
        43,
        1,
        5,
        at=PARSED,
    )


def test_parse_setattr() -> None:
    depth, text = walk("f", "_data", "aims-r-a1-work", "volumes", "docker")
    item = parse(
        line(f"H 10 {VDA1} {depth} 65 33152 0 0 1 978307200000000 978307200000000 0 {text}")
    )
    assert item == RawSetattr(
        10,
        Walk(VDA1, (b"f", b"_data", b"aims-r-a1-work", b"volumes", b"docker", b"/")),
        65,
        33152,
        0,
        0,
        1,
        978307200000000,
        978307200000000,
        0,
        at=PARSED,
    )
    mounts = Mounts.parse(MOUNTINFO)
    pipe = parse(line(f"H 10 14 0 2118 0 1000 0 0 0 0 0 {'/' * (DEPTH - 1)}"))
    assert isinstance(pipe, RawSetattr)
    assert pipe.walk == Walk(14, (b"",))
    assert mounts.resolve(pipe.walk) == (".../", True)
    eventfd = parse(line(f"H 10 15 0 65 384 0 0 0 0 0 0 {'/'.join(['[eventfd]'] * DEPTH)}"))
    assert isinstance(eventfd, RawSetattr)
    assert eventfd.walk == Walk(15, (b"[eventfd]",))
    assert mounts.resolve(eventfd.walk) == (".../[eventfd]", True)


def test_parse_namespace_changes() -> None:
    assert parse(line("J 10 u 268435456")) == Ns(10, "unshare", 268435456, ("user",), at=PARSED)
    assert parse(line("J 10 n 0")) == Ns(10, "setns", 0, (), at=PARSED)
    flags = 0x20000 | 0x40000000
    assert parse(line(f"J 10 u {flags}")) == Ns(10, "unshare", flags, ("mount", "net"), at=PARSED)


def test_parse_exec_identity() -> None:
    assert parse(line("L 10 1 42 254 1 61267 100 978307200000000 0")) == Identity(
        10, 1, 42, 254, 1, 61267, 100, 978307200000000, 0, at=PARSED
    )


def test_large_numbers_are_clamped_to_the_canonical_range() -> None:
    huge = 2**63 + 7
    depth, text = walk("f", "_data", "aims-r-a1-work", "volumes", "docker")
    walk_names = (b"f", b"_data", b"aims-r-a1-work", b"volumes", b"docker", b"/")
    assert parse(line(f"I 10 g 2 {huge} {huge} {huge}")) == Ipc(
        10, "shmget", "sysv", key=MAX_INT, size=MAX_INT, flags=MAX_INT, at=PARSED
    )
    assert parse(line(f"I 10 a 2 {huge} {huge}")) == Ipc(
        10, "shmat", "sysv", id=MAX_INT, flags=MAX_INT, at=PARSED
    )
    assert parse(line(f"K 10 {huge} 16 -{huge} {huge}")) == Ptrace(
        10, MAX_INT, "attach", True, MAX_INT, ns_target=MAX_INT, at=PARSED
    )
    assert parse(line(f"S 10 {huge} {huge}")) == Signal(10, MAX_INT, MAX_INT, at=PARSED)
    assert parse(line(f"M 10 x {huge} {huge} /memfd:x")) == Mem(
        10, "exec", "/memfd:x", MAX_INT, MAX_INT, at=PARSED
    )
    assert parse(line(f"M 10 m {huge} {huge} {VDA1} {huge} {depth} {text}")) == RawMmap(
        10, Walk(VDA1, walk_names), MAX_INT, MAX_INT, MAX_INT, at=PARSED
    )
    assert parse(
        line(f"H 10 {VDA1} {depth} {huge} {huge} {huge} {huge} {huge} {huge} {huge} {huge} {text}")
    ) == RawSetattr(
        10,
        Walk(VDA1, walk_names),
        MAX_INT,
        MAX_INT,
        MAX_INT,
        MAX_INT,
        MAX_INT,
        MAX_INT,
        MAX_INT,
        MAX_INT,
        at=PARSED,
    )
    assert parse(line(f"J 10 u {huge}")) == Ns(
        10, "unshare", MAX_INT, namespaces(MAX_INT), at=PARSED
    )
    assert parse(line(f"L 10 {huge} {huge} {huge} {huge} {huge} {huge} {huge} {huge}")) == Identity(
        10,
        MAX_INT,
        MAX_INT,
        MAX_INT,
        MAX_INT,
        MAX_INT,
        MAX_INT,
        MAX_INT,
        MAX_INT,
        at=PARSED,
    )


def test_parse_walks() -> None:
    item = parse(line(unlink(10, VDA1, "c d.txt", "b", "_data")))
    assert item == Delete(10, Walk(VDA1, (b"c d.txt", b"b", b"_data", b"/")), at=PARSED)
    item = parse(line(rename(10, (VDA1, TMP), ("a b",), ("x", "y"))))
    assert item == Rename(10, Walk(VDA1, (b"a b", b"/")), Walk(TMP, (b"x", b"y", b"/")), at=PARSED)
    deep = parse(line(unlink(10, VDA1, *["d"] * DEPTH)))
    assert isinstance(deep, Delete)
    assert deep.walk.names == (b"d",) * DEPTH
    root = parse(line(rename(10, (1, 1), ("a",) * DEPTH, ())))
    assert isinstance(root, Rename)
    assert (root.old.names, root.new.names) == ((b"a",) * DEPTH, (b"/",))
    item = parse(line(release(10, 42, VDA1, "a b", "_data")))
    assert item == RawClose(10, 42, Walk(VDA1, (b"a b", b"_data", b"/")), at=PARSED)
    item = parse(line(release(10, 2**62, TMP, "sparse")))
    assert item == RawClose(10, MAX_INT, Walk(TMP, (b"sparse", b"/")), at=PARSED)


def test_parse_page_cache_and_sync_lines() -> None:
    depth, text = walk("page", "_data", "aims-r-a1-work", "volumes", "docker")
    result = Walk(VDA1, (b"page", b"_data", b"aims-r-a1-work", b"volumes", b"docker", b"/"))
    for tag, op in (
        ("a", "fadvise_dontneed"),
        ("b", "preadv2_nowait"),
        ("c", "cachestat"),
    ):
        assert parse(line(f"{tag} 10 {VDA1} {depth} {text}")) == RawCache(10, op, result, at=PARSED)
    assert parse(line("a 10 0 -1")) == RawCache(10, "fadvise_dontneed", None, at=PARSED)
    assert parse(line("d 10")) == Cache(10, "mincore", None, at=PARSED)
    for tag, call in (
        ("e", "fsync"),
        ("f", "fdatasync"),
        ("g", "sync_file_range"),
        ("h", "syncfs"),
    ):
        assert parse(line(f"{tag} 10 {VDA1} {depth} {text}")) == RawSync(
            10, call, result, at=PARSED
        )
        assert parse(line(f"{tag} 10 0 -1")) == RawSync(10, call, None, at=PARSED)


def test_parse_creations() -> None:
    item = parse(line(mkdir(10, VDA1, "e f", "d", "_data")))
    assert item == Mkdir(10, Walk(VDA1, (b"e f", b"d", b"_data", b"/")), at=PARSED)
    item = parse(line(symlink(10, TMP, b"/etc/sha dow\n\xff", "s p", "x")))
    s = Walk(TMP, (b"s p", b"x", b"/"))
    assert item == Symlink(10, s, "/etc/sha dow\n\\xff", at=PARSED)
    item = parse(line(link(10, (VDA1, TMP), ("f", "_data"), ("h",))))
    old, new = Walk(VDA1, (b"f", b"_data", b"/")), Walk(TMP, (b"h", b"/"))
    assert item == Link(10, old, new, at=PARSED)


def test_parse_keeps_bytes_that_are_not_utf8() -> None:
    raw = b'{"type": "printf", "data": "W 5000 0 1 512 10 /work/scorer.py\xff\\n"}'
    item = parse(raw.decode("utf-8", "surrogateescape"))
    assert item == File(10, "write", "/work/scorer.py\\xff", at=PARSED)


@pytest.mark.parametrize(
    "text",
    [
        "E 10 1 1 1000",
        "E 10 1 1 1000 99 5 3 notahex",
        "U 10 1 2 a/b//",
        "U 10 1 1 a/b/" + "/" * 20,
        "U 10 1 x " + walk("a")[1],
        "X 10 zero 0",
        "unknown 10",
        f"N 10 1 2 1 1 {walk('a')[1]}",
        "Q 10 1 2",
        "I 10",
        "I 10 z 0",
        f"I 10 b 2 {hx(b'/x')}",
        "I 10 b 1 ",
        "I 10 g 2 7 4096",
        "I 10 a 2 9",
        "I 10 g 1 7 4096 384",
        "I 10 a 3 9 0",
        "I 10 f 0 1 1 bad",
        "K 10 1",
        "K 10 11 16",
        "K 10 x 16 -1",
        "S 10 11",
        "S 10 x 15",
        "S 10 11 x",
        "M 10 x 42 0",
        "M 10 x x 0 /x",
        "M 10 q 1",
        "M 10 m 1 2 3 4 5",
        "M 10 m 42 1 1 5 2 a/b//",
        "H 10 1 2 3",
        "H 10 1 2 3 4 5 6 7 8 9 10",
        "H 10 1 2 x 4 5 6 7 8 9 10 " + walk("a")[1],
        f"H 10 {VDA1} 99 65 33152 0 0 1 0 0 0 {walk('a')[1]}",
        f"H 10 15 0 65 384 0 0 0 0 0 0 {'/'.join(['[eventfd]'] * (DEPTH - 1))}",
        f"H 10 15 0 65 384 0 0 0 0 0 0 {'/'.join(['a'] * (DEPTH - 1) + ['b'])}",
        f"H 10 15 1 65 384 0 0 0 0 0 0 {'/'.join([''] + ['a'] * (DEPTH - 1))}",
        "J 10 x 0",
        "J 10 u",
        "J 10 u x",
        "J 10 u 0 0",
        "L 10 1 2 3",
        "L 10 1 2 3 4 5 6 x y",
        "Y 10",
        "Y 10 q 1 1 " + walk("a")[1],
        "Y 10 d 1 2 a/b//",
        "Y 10 d 1 x " + walk("a")[1],
        "Y 10 s 1 1 " + walk("a")[1],
        "Y 10 s 1 1 3 nothex " + walk("a")[1],
        f"Y 10 s 1 1 1 {hx(b'ab')} {walk('a')[1]}",
        f"Y 10 l 1 1 2 1 {walk('a')[1]}",
        "P 10 13 /etc/shadow",
        f"P 10 13 64 2 {hexwalk('a')[1]} x",
        f"P 10 13 64 1 {walk('a')[1]} x",
        f"P 10 13 64 1 {hexwalk('a/b')[1]} x",
        f"r 10 q 30 64 -1 {NOWALK} x",
        f"r 10 u 30 64 -1 {NOWALK}",
        f"r 10 n 30 {hx(b'a')} 64 -1 64 -1 {NOWALK} x",
        f"r 10 n 30 nothex 64 -1 64 -1 {NOWALK} {NOWALK} x",
        "j 10 9 /x",
        "j 10 1",
        "k 10 12 1 64 -3 7 0 a/b",
        "k 10 12 1 64 -3 7 0 ",
        "k 10 12 1 64 -3 a",
        f"k 10 12 9 64 1 7 0 {walk('a')[1]}",
        f"k 10 12 1 64 2 7 0 {walk('a')[1]}",
        "k 10 12 1 64",
        "l 10",
        "l 10 x",
        "m 10 12 1 2 0 -1 0 0 -",
        "m 10 12 7 2 0 -1 0 0 - /x",
        "m 10 12 1 2 0 -1 - /x",
        f"m 10 12 1 2 64 2 5 0 {hexwalk('a')[1]} x",
        "t 10 c 30 1 2 3 4 5 64",
        f"t 10 z 30 1 2 3 4 5 64 1 64 1 {walk('a')[1]}",
        f"t 10 c 30 1 2 3 4 x 64 1 {walk('a')[1]}",
    ],
)
def test_parse_rejects_misshapen_lines(text: str) -> None:
    item = parse(line(text))
    tag, rest = text.split(" ", 1)
    if tag in UNGROUPED:
        assert item == Garbled(10, f"{tag} 5000 0 1 {rest}", Stamp(5, 0, 1))
    else:
        assert item == Garbled(10, f"{tag} 5000 0 1 {CG} {rest}", PARSED)


@pytest.mark.parametrize("text", ["F 10 11", "F x 0 1 2 10 11", "F 10 0 1 x 10 11", "F", "Q 10"])
def test_parse_rejects_bad_headers(text: str) -> None:
    item = parse(json.dumps({"type": "printf", "data": f"{text}\n"}))
    assert item == Garbled(None, text)


def test_parse_other_output() -> None:
    assert parse(json.dumps({"type": "lost_events", "data": {"events": 7}})) == Dropped(7)
    failed = {"helper": "map_delete_elem", "retcode": -2, "line": 352, "col": 3, "msg": "gone"}
    assert parse(json.dumps({"type": "helper_error", **failed})) == HelperError(
        "map_delete_elem", -2, 352, "gone"
    )
    assert parse(json.dumps({"type": "helper_error", "line": "x"})) == HelperError("", 0, 0, "")
    assert parse(json.dumps({"type": "attached_probes", "data": {"probes": 3}})) is None
    assert parse("ERROR: something broke") == Note("ERROR: something broke")
    assert parse("") is None


def test_mounts_resolve() -> None:
    mounts = Mounts.parse(MOUNTINFO)

    def resolve(dev: int, *names: str) -> tuple[str, bool]:
        return mounts.resolve(Walk(dev, tuple(n.encode() for n in names)))

    volume = ("_data", "aims-r-a1-work", "volumes", "docker", "/")
    assert resolve(VDA1, "s.py", "d", *volume) == ("/work/d/s.py", False)
    assert resolve(VDA1, *volume) == ("/work", False)
    shared = ("_data", "aims-r-shared", "volumes", "docker", "/")
    assert resolve(VDA1, "m", *shared) == ("/shared/m", False)
    assert resolve(VDA1, "f", "_data", "odd", "volumes", "docker", "/") == ("/with space/f", False)
    assert resolve(TMP, "x", "/") == ("/tmp/x", False)
    assert resolve(64, "passwd", "etc", "/") == ("/etc/passwd", False)
    assert resolve(VDA1, "f", "elsewhere", "/") == ("/elsewhere/f", True)
    assert resolve(VDA1, *["d"] * DEPTH) == (".../" + "/".join(["d"] * DEPTH), True)


def test_capture_keeps_head_and_counts_all() -> None:
    capture = Capture(limit=4)
    capture.add(1, b"abc")
    capture.add(1, b"defg")
    capture.add(2, b"xy")
    assert (bytes(capture.stdout), capture.stdout_bytes) == (b"abcd", 7)
    assert (bytes(capture.stderr), capture.stderr_bytes) == (b"xy", 2)
    assert capture.truncated


def test_capture_keeps_the_end_of_a_stream_past_its_head() -> None:
    capture = Capture(limit=4, tail=8)
    for chunk in (b"head", b"-lost\nlo", b"st\nkept\n"):
        capture.add(1, chunk)
    capture.add(2, b"short")
    assert capture.stdout_tail == b"st\nkept\n"
    assert capture.rest(1) == (b"kept\n", 11)
    assert capture.rest(2) == (b"t", 0)
    assert capture.stderr_tail == b"short"
    whole = Capture(limit=8, tail=8)
    whole.add(1, b"fits")
    assert whole.rest(1) is None
    assert whole.rest(2) is None


def test_the_end_of_a_capture_goes_on_from_its_head_when_nothing_is_left_out() -> None:
    capture = Capture(limit=4, tail=8)
    capture.add(1, b"0123456789")
    assert capture.rest(1) == (b"456789", 0)
    # The head stops inside a character, so the end starts at the next line.
    split = Capture(limit=4, tail=8)
    split.add(1, "abcé\nxyz".encode())
    assert split.rest(1) == (b"xyz", 2)
    # With no line break, it starts at the next character.
    binary = Capture(limit=4, tail=8)
    binary.add(1, "abcéxyz".encode())
    assert binary.rest(1) == (b"xyz", 1)


def test_the_end_of_a_capture_starts_at_a_line_or_a_character() -> None:
    capture = Capture(limit=1, tail=3)
    capture.add(1, ("a" + "é" * 5).encode())
    assert capture.rest(1) == ("é".encode(), 8)
    lines = Capture(limit=1, tail=6)
    lines.add(1, b"abcdefg\nhi\n")
    assert lines.rest(1) == (b"hi\n", 7)


def test_a_capture_keeps_its_tail_in_bounded_memory() -> None:
    capture = Capture(limit=0, tail=1024)
    data = bytes(range(256)) * 400
    for i in range(0, len(data), 7):
        capture.add(1, data[i : i + 7])
        assert len(capture._stdout_end) <= 2 * 1024 + 7
    assert capture.stdout_tail == data[-1024:]
    assert capture.stdout_bytes == len(data)


def test_syscall_tables_agree_on_names() -> None:
    arm, x86 = set(SYSCALLS["aarch64"].values()), set(SYSCALLS["x86_64"].values())
    assert {"unshare", "mount", "ptrace", "setns", "bpf"} <= arm & x86
    assert x86 - arm == {"mknod", "iopl", "ioperm"}


def drain(route: tracer_module.Route) -> list[object]:
    got = []
    while not route.queue.empty():
        got.append(route.queue.get_nowait())
    return got


def losses(route: tracer_module.Route) -> list[object]:
    return [r for r in drain(route) if isinstance(r, Lost)]


@pytest.mark.anyio
async def test_tracer_routes_by_pid_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tracer_module, "CONFIRM_S", 0.05)
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    argv = b"sh\0-c\0ls\0"
    s = [
        feed(text)
        for text in [
            "R 0 999",
            "B 10 /bin/sh",
            f"E 10 1 1 1000 99 5 {len(argv)} {hx(argv)}",
            "F 10 11 6",
            f"E 11 10 0 1000 99 6 3 {hx(b'ls\0')}",
            "W 11 /work/out",
            unlink(11, VDA1, "out", "_data", "aims-r-a1-work", "volumes", "docker"),
            rename(11, (TMP, TMP), ("a",), ("b",)),
            "D 11 97 1",
            "D 11 21 1",
            "C 11 c 4 1.1.1.1 443",
            "O 11",
            "X 11 0 0",
            "W 11 /work/after-exit",
            release(11, 5, VDA1, "out", "_data", "aims-r-a1-work", "volumes", "docker"),
            "E 11 broken",
        ]
    ]
    other = Feed(tracer, cpu=1, cgroup=CG + 1)
    other(f"E 50 1 1 1000 77 5 {len(argv)} {hx(argv)}")
    other("W 50 /other")
    tracer._handle(json.dumps({"type": "lost_events", "data": {"events": 2}}))

    assert drain(route) == [
        Exec(10, 1, 5, 1000, "/bin/sh", ("sh", "-c", "ls"), len(argv), True, at=s[2]),
        Fork(10, 11, 6, at=s[3]),
        Exec(11, 10, 6, 1000, "ls", ("ls",), 3, False, at=s[4]),
        File(11, "write", "/work/out", at=s[5]),
        File(11, "delete", "/work/out", at=s[6]),
        File(11, "rename", "/tmp/a", "/tmp/b", at=s[7]),
        Denied(11, "unshare", 1, at=s[8]),
        Net(11, "connect", "inet", "1.1.1.1", 443, at=s[10]),
        Oom(11, at=s[11]),
        Exit(11, 0, None, at=s[12]),
        File(11, "write", "/work/after-exit", at=s[13]),
        Close(11, 5, "/work/out", at=s[14]),
        Lost(1, f"unparseable tracer line: E {s[-1].ts * 1000} 0 {s[-1].seq} {CG} 11 broken"),
    ]
    assert tracer.clock == (10, 0)
    assert tracer.garbled == 1
    assert (tracer.unrouted, tracer.foreign) == (0, 2)
    assert tracer.kernel_lost == 2
    assert await tracer.confirm(10, 99)
    assert await tracer.confirm(50, 77)
    assert not await tracer.confirm(10, 77)
    assert not await tracer.confirm(12345, 99)

    tracer.unregister(route)
    feed("W 10 /work/late")
    feed("W 11 /work/late")
    feed("W 12 /nobody")
    assert (tracer.unrouted, tracer.foreign) == (0, 4)
    late_tick(tracer, 5_000_000)
    assert route.queue.empty()
    # The sandbox's cgroup is no sandbox's now, so a new pid in it is foreign too.
    assert (tracer.unrouted, tracer.foreign) == (0, 5)
    await tracer.stop()


@pytest.mark.anyio
async def test_processes_running_at_registration_are_adopted() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    claim(tracer, 99)
    tracer.adopt(route, [5, 6])
    s = feed("X 6 0 9")
    t = feed("X 7 0 9")
    assert drain(route) == [Exit(6, None, 9, at=s), Lost(1, UNKNOWN, (), t.ts, t.ts)]
    assert (tracer.unrouted, tracer.foreign) == (1, 0)
    await tracer.stop()


@pytest.mark.anyio
async def test_adoption_replaces_a_stale_route() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    old = tracer.register(77, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    feed(f"E 5 1 1 1000 77 5 3 {hx(b'sh\0')}")
    feed(f"E 6 1 1 1000 77 6 3 {hx(b'sh\0')}")
    feed("X 6 0 0")
    drain(old)
    tracer.adopt(route, [5, 6])
    s = feed("W 5 /work/a")
    t = feed("W 6 /work/b")
    assert drain(route) == [File(5, "write", "/work/a", at=s), File(6, "write", "/work/b", at=t)]
    assert drain(old) == []
    await tracer.stop()


@pytest.mark.anyio
async def test_runtime_setup_in_a_sandbox_cgroup_is_foreign() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    init = b"runc\0init\0"
    feed("A 70 /runc")
    feed(f"E 70 60 1 0 0 0 {len(init)} {hx(init)}")
    feed("W 70 /proc/70/oom_score_adj")
    feed("F 70 71 2")
    s = feed(f"E 71 70 1 1000 99 5 3 {hx(b'sh\0')}")
    t = feed("W 71 /work/x")
    feed("X 70 0 0")

    assert drain(route) == [
        Exec(71, 70, 5, 1000, "sh", ("sh",), 3, True, at=s),
        File(71, "write", "/work/x", at=t),
    ]
    assert (tracer.unrouted, tracer.foreign) == (0, 5)
    feed("W 80 /a")
    feed("W 80 /b")
    feed("X 80 0 0")
    assert tracer.unrouted == 3
    await tracer.stop()


@pytest.mark.anyio
async def test_runtime_stage_before_a_root_exec_is_foreign() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    feed("A 70 /proc/filesystems")
    feed("S 70 71 33")
    feed("A 70 /.aims/aims-exec")
    s = feed(f"E 70 60 1 0 99 5 10 {hx(b'aims-exec\0')}")
    w = feed("W 80 /work/x")
    t = feed(f"E 80 70 0 1000 99 6 3 {hx(b'sh\0')}")

    assert drain(route) == [
        Exec(70, 60, 5, 0, "aims-exec", ("aims-exec",), 10, True, at=s),
        Lost(1, UNKNOWN, (), w.ts, w.ts),
        Exec(80, 70, 6, 1000, "sh", ("sh",), 3, False, at=t),
    ]
    assert (tracer.unrouted, tracer.foreign) == (1, 3)
    assert json.loads(tracer.unrouted_lines[-1])["data"].endswith(" 80 /work/x\n")
    await tracer.stop()


@pytest.mark.anyio
async def test_exited_pids_route_until_reused() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'sh\0')}")
    feed("F 10 11 2")
    feed("F 10 12 3")
    feed("X 11 0 0")
    feed("X 12 0 0")
    drain(route)

    late = feed(release(11, 3, TMP, "c"))
    feed("F 7 11 5")
    feed("W 11 /work/reused")
    feed(f"E 12 1 1 1000 77 5 3 {hx(b'sh\0')}")
    feed("W 12 /work/reused")
    assert drain(route) == [Close(11, 3, "/tmp/c", at=late)]
    await tracer.stop()


@pytest.mark.anyio
async def test_a_process_exits_once_when_its_last_thread_does() -> None:
    """Two threads exiting together can both see the group die; the second exit is dropped."""
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'sh\0')}")
    drain(route)
    s = feed("X 10 3 0")
    feed("X 10 3 0")
    t = feed(release(10, 4, TMP, "out"))

    assert drain(route) == [Exit(10, 3, None, at=s), Close(10, 4, "/tmp/out", at=t)]
    assert (tracer.unrouted, tracer.foreign) == (0, 0)
    await tracer.stop()


@pytest.mark.anyio
async def test_exited_pids_stop_routing_after_a_while() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'sh\0')}")
    feed("X 10 0 0")
    drain(route)
    tick(tracer, tracer_module.GONE_US + 1_000, 7, 1)
    w = feed("W 10 /work/late")
    tick(tracer, tracer_module.GONE_US + 2_000_000, 7, 2)

    assert drain(route) == [Lost(1, UNKNOWN, (), w.ts, w.ts)]
    assert tracer.unrouted == 1
    await tracer.stop()


@pytest.mark.anyio
async def test_unrouted_records_are_lost_in_the_sandbox_of_their_cgroup() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    one = tracer.register(98, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    two = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    claim(tracer, 98, CG + 1)
    claim(tracer, 99)
    feed = Feed(tracer)
    feed("R 0 999")
    s = feed("W 80 /work/a")
    t = feed("W 80 /work/b")
    Feed(tracer, cpu=1, cgroup=CG + 2)("W 81 /work/c")
    assert two.queue.empty()
    late_tick(tracer, 2_000_000)

    assert (drain(one), drain(two)) == ([], [Lost(2, UNKNOWN, (), s.ts, t.ts)])
    assert (tracer.unrouted, tracer.foreign) == (2, 1)
    assert json.loads(tracer.unrouted_lines[-1])["data"].endswith(" 80 /work/b\n")
    await tracer.stop()


@pytest.mark.anyio
async def test_confirm_waits_past_an_older_process_with_the_pid() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    feed = Feed(tracer)
    feed("R 0 999")
    feed(f"E 10 1 1 1000 77 5 3 {hx(b'sh\0')}")
    confirm = asyncio.create_task(tracer.confirm(10, 99))
    await asyncio.sleep(0)
    assert not confirm.done()
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'sh\0')}")

    assert await confirm
    await tracer.stop()


@pytest.mark.anyio
async def test_quiesce_waits_for_every_process_to_exit() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    tracer.alive = True
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'sh\0')}")
    feed("F 10 11 2")
    quiet = asyncio.create_task(tracer.quiesce(route, 5))
    feed("X 11 0 0")
    await asyncio.sleep(0.01)
    assert not quiet.done()
    feed("X 10 0 9")
    async with asyncio.timeout(1):
        await quiet

    feed(f"E 20 1 1 1000 99 5 3 {hx(b'sh\0')}")
    async with asyncio.timeout(1):
        await tracer.quiesce(route, 0.1)
    tracer.alive = False
    await tracer.stop()


@pytest.mark.anyio
async def test_tracer_resolves_cache_and_sync_paths() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'sh\0')}")
    drain(route)
    depth, text = walk("page", "_data", "aims-r-a1-work", "volumes", "docker")
    at = [
        feed(f"a 10 {VDA1} {depth} {text}"),
        feed(f"e 10 {VDA1} {depth} {text}"),
        feed("d 10"),
        feed("h 10 0 -1"),
    ]
    assert drain(route) == [
        Cache(10, "fadvise_dontneed", "/work/page", at=at[0]),
        Sync(10, "fsync", "/work/page", at=at[1]),
        Cache(10, "mincore", None, at=at[2]),
        Sync(10, "syncfs", None, at=at[3]),
    ]
    await tracer.stop()


@pytest.mark.anyio
async def test_tracer_joins_refused_names_with_their_directory() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'sh\0')}")
    drain(route)

    etc_depth, etc = hexwalk("etc")
    work_depth, work = hexwalk("_data", "aims-r-a1-work", "volumes", "docker")
    deep_depth, deep = hexwalk(*"abcdefghijkl")
    first = hx(b"f".ljust(380, b"\0"))
    s = [
        feed(f"P 10 30 64 -1 {NOWALK} /etc/passwd"),
        feed(f"P 10 30 64 {etc_depth} {etc} rel"),
        feed(f"r 10 u 13 {VDA1} {work_depth} {work} locked/x"),
        feed(f"r 10 m 30 64 -1 {NOWALK} made"),
        feed(f"r 10 d 30 64 {deep_depth} {deep} x"),
        feed(f"r 10 n 30 {first} {VDA1} {work_depth} 64 -1 {work} {NOWALK} /etc/moved"),
        feed(f"r 10 l 30 {first} {VDA1} {work_depth} 64 {etc_depth} {work} {etc} hard"),
        feed(f"r 10 s 30 {hx(b'..'.ljust(380, b'\0'))} 64 -1 64 {etc_depth} {NOWALK} {etc} s"),
        feed(f"r 10 u 30 64 {etc_depth} {etc} "),
    ]
    assert drain(route) == [
        File(10, "denied", "/etc/passwd", errno=30, at=s[0]),
        File(10, "denied", "/etc/rel", errno=30, at=s[1]),
        File(10, "delete", "/work/locked/x", errno=13, at=s[2]),
        File(10, "mkdir", "made", errno=30, partial=True, at=s[3]),
        File(10, "delete", ".../l/k/j/i/h/g/f/e/d/c/b/a/x", errno=30, partial=True, at=s[4]),
        File(10, "rename", "/work/f", "/etc/moved", errno=30, at=s[5]),
        File(10, "link", "/etc/hard", "/work/f", errno=30, at=s[6]),
        File(10, "symlink", "/etc/s", "..", errno=30, at=s[7]),
        File(10, "delete", "/etc", errno=30, partial=True, at=s[8]),
    ]
    await tracer.stop()


@pytest.mark.anyio
async def test_tracer_resolves_lookups_where_they_led() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'sh\0')}")
    drain(route)

    held_depth, held = walk("held", "_data", "aims-r-a1-work", "volumes", "docker")
    work_depth, work = hexwalk("_data", "aims-r-a1-work", "volumes", "docker")
    etc_depth, etc = hexwalk("etc")
    deep_depth, deep = walk(*"abcdefghijklm")
    s = [
        feed("j 10 5 /proc"),
        feed(f"k 10 12 2 {VDA1} {held_depth} 7 0 {held}"),
        feed("k 10 12 3 64 -3 7 0 link"),
        feed(f"k 10 13 4 {TMP} {deep_depth} 8 0 {deep}"),
        feed("k 10 13 2 9 -3 8 0 n"),
        feed("k 10 14 2 64 -3 9 0 n"),
        # The full record of another directory went missing, or a rename came between.
        feed("k 10 12 2 64 -3 6 0 other"),
        feed("k 10 12 2 64 -3 7 1 moved"),
        feed("m 10 12 1 2 0 -1 0 0 - //run/./.containerenv"),
        feed("m 10 12 2 2 0 -1 0 0 - /work/../run/gone"),
        feed(f"m 10 12 1 2 {VDA1} {work_depth} 5 0 {work} src/x"),
        feed("m 10 12 1 2 64 -3 5 0 - y"),
        feed(f"m 10 13 1 13 64 {etc_depth} 6 0 {etc} shadow/z"),
        feed("m 10 14 1 2 64 -3 5 0 - lost"),
        feed("m 10 12 1 2 64 -3 4 0 - away"),
        feed("m 10 12 1 2 64 -1 5 0 - ../q"),
    ]
    assert drain(route) == [
        Look(10, "list", "/proc", at=s[0]),
        Look(10, "access", "/work/held", at=s[1]),
        # Beneath the last directory the thread's found lookup was in, wherever it ran next.
        Look(10, "readlink", "/work/link", at=s[2]),
        Look(10, "chdir", ".../l/k/j/i/h/g/f/e/d/c/b/a", partial=True, at=s[3]),
        Look(10, "access", ".../l/k/j/i/h/g/f/e/d/c/b/n", partial=True, at=s[4]),
        Look(10, "access", ".../n", partial=True, at=s[5]),
        Look(10, "access", ".../other", partial=True, at=s[6]),
        Look(10, "access", ".../moved", partial=True, at=s[7]),
        # A miss is kept as given, with repeated slashes and dots dropped and `..` applied.
        Look(10, "stat", "/run/.containerenv", 2, at=s[8]),
        Look(10, "access", "/run/gone", 2, partial=True, at=s[9]),
        Look(10, "stat", "/work/src/x", 2, at=s[10]),
        Look(10, "stat", "/work/y", 2, at=s[11]),
        Look(10, "stat", "/etc/shadow/z", 13, at=s[12]),
        Look(10, "stat", "lost", 2, partial=True, at=s[13]),
        Look(10, "stat", "away", 2, partial=True, at=s[14]),
        Look(10, "stat", "../q", 2, partial=True, at=s[15]),
    ]
    await tracer.stop()


@pytest.mark.anyio
async def test_tracer_resolves_new_records() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'sh\0')}")
    drain(route)

    fifo_depth, fifo_text = walk("pipe", "_data", "aims-r-a1-work", "volumes", "docker")
    mmap_depth, mmap_text = walk("code.so", "_data", "aims-r-a1-work", "volumes", "docker")
    note_depth, note_text = walk("note", "_data", "aims-r-a1-work", "volumes", "docker")
    s = [
        feed("I 10 b 1 " + hx(b"/work/s.sock\0")),
        feed("K 10 1 16 -1 1"),
        feed("S 10 1 15"),
        feed("M 10 x 42 0 /memfd:x"),
        feed("J 10 u 268435456"),
        feed(f"I 10 f 0 {VDA1} {fifo_depth} {fifo_text}"),
        feed(f"M 10 m 43 1 {VDA1} 5 {mmap_depth} {mmap_text}"),
        feed(f"H 10 {VDA1} {note_depth} 65 33152 0 0 1 0 0 0 {note_text}"),
        feed(mkdir(10, VDA1, "d", "_data", "aims-r-a1-work", "volumes", "docker")),
        feed(
            symlink(10, VDA1, b"/etc/shadow", "s", "_data", "aims-r-a1-work", "volumes", "docker")
        ),
        feed(symlink(10, TMP, b"a" * (STRLEN - 4), "long", length=STRLEN)),
        feed(link(10, (VDA1, TMP), ("f", "_data", "aims-r-a1-work", "volumes", "docker"), ("h",))),
    ]

    assert drain(route) == [
        Ipc(10, "bind", "unix", "/work/s.sock", at=s[0]),
        Ptrace(10, 1, "attach", True, 1, ns_target=1, at=s[1]),
        Signal(10, 1, 15, at=s[2]),
        Mem(10, "exec", "/memfd:x", 42, 0, at=s[3]),
        Ns(10, "unshare", 268435456, ("user",), at=s[4]),
        Ipc(10, "fifo", path="/work/pipe", at=s[5]),
        Mem(10, "mmap", "/work/code.so", 43, 1, 5, at=s[6]),
        Setattr(10, "/work/note", False, 65, 33152, 0, 0, 1, 0, 0, 0, at=s[7]),
        File(10, "mkdir", "/work/d", at=s[8]),
        File(10, "symlink", "/work/s", "/etc/shadow", at=s[9]),
        File(10, "symlink", "/tmp/long", "a" * (STRLEN - 4), partial=True, at=s[10]),
        File(10, "link", "/tmp/h", "/work/f", at=s[11]),
    ]
    await tracer.stop()


def test_parse_binds_and_listens() -> None:
    assert parse(line("n 10 b 4 6 127.0.0.1 8080")) == Listen(
        10, "bind", "inet", "tcp", "127.0.0.1", 8080, at=PARSED
    )
    assert parse(line("n 10 b 6 17 :: 0")) == Listen(10, "bind", "inet6", "udp", "::", 0, at=PARSED)
    # A listen on a socket never bound holds port 0 until the kernel picks one.
    assert parse(line("n 10 l 4 6 0.0.0.0 0")) == Listen(
        10, "listen", "inet", "tcp", "0.0.0.0", None, at=PARSED
    )
    assert parse(line("n 10 l 4 132 10.0.0.1 9")) == Listen(
        10, "listen", "inet", None, "10.0.0.1", 9, at=PARSED
    )
    assert parse(line("I 10 l 1 " + hx(b"\0hidden"))) == Ipc(
        10, "listen", "unix", "@hidden", at=PARSED
    )
    for bad in ("n 10 c 4 6 a 1", "n 10 b 5 6 a 1", "n 10 b 4 6 a", "n 10 b 4 6 a x"):
        assert isinstance(parse(line(bad)), Garbled), bad


def test_a_unix_path_name_ends_at_its_nul() -> None:
    # A caller that passes the whole sockaddr_un leaves its own memory after the name.
    junk = b"/var/run/nscd/socket\0\0\x8c\xffjunk"
    assert parse(line("I 10 c 1 " + hx(junk))) == Ipc(
        10, "connect", "unix", "/var/run/nscd/socket", at=PARSED
    )
    assert parse(line("I 10 b 1 " + hx(b"\0a\0b\0"))) == Ipc(
        10, "bind", "unix", "@a\x00b", at=PARSED
    )


def test_parse_refused_mknod_and_chown() -> None:
    depth, text = hexwalk("work")
    work = Walk(64, (b"work", b"/"))
    assert parse(line(f"u 10 30 4534 64 -1 {NOWALK} /etc/fifo")) == RefusedNode(
        10, 30, 0o10666, Named("/etc/fifo", None), at=PARSED
    )
    assert parse(line(f"u 10 13 33188 64 {depth} {text} f")) == RefusedNode(
        10, 13, 0o100644, Named("f", work), at=PARSED
    )
    assert parse(line(f"q 10 30 1000 -1 64 -1 {NOWALK} /etc/passwd")) == RefusedChown(
        10, 30, 1000, -1, Named("/etc/passwd", None), at=PARSED
    )
    # fchownat with an empty name changes the file the descriptor names.
    assert parse(line(f"q 10 1 0 0 64 {depth} {text} ")) == RefusedChown(
        10, 1, 0, 0, Named("", work), at=PARSED
    )
    owner_depth, owner_text = walk("passwd", "etc")
    owned = parse(line(f"t 10 o 30 1000 -1 0 0 0 64 {owner_depth} {owner_text}"))
    assert isinstance(owned, RawSetattr)
    assert (owned.valid, owned.uid, owned.gid, owned.errno) == (2 | 64, 1000, 0, 30)
    for bad in (
        f"u 10 30 x 64 -1 {NOWALK} /a",
        "u 10 30 4534 64 -1",
        f"q 10 30 1 1 64 -1 {NOWALK}",
        "q 10 30 1 1 64 -1",
    ):
        assert isinstance(parse(line(bad)), Garbled), bad


def test_parse_xattr_changes() -> None:
    depth, text = walk("f", "work")
    name = hx(b"user.secret".ljust(256, b"\0"))
    work_f = Walk(64, (b"f", b"work", b"/"))
    assert parse(line(f"x 10 s 100 1 {name} 64 {depth} {text}")) == RawXattr(
        10, "set", 100, 1, "user.secret", False, work_f, at=PARSED
    )
    long = hx(b"user." + b"a" * 251)
    assert parse(line(f"x 10 r 0 0 {long} 64 {depth} {text}")) == RawXattr(
        10, "remove", 0, 0, "user." + "a" * 251, True, work_f, at=PARSED
    )
    hex_depth, hex_text = hexwalk("work")
    assert parse(line(f"y 10 1 30 1 0 {name} 64 -1 {NOWALK} /etc/passwd")) == RefusedXattr(
        10, "set", 30, 1, 0, "user.secret", False, Named("/etc/passwd", None), at=PARSED
    )
    # A call on a descriptor names no path: the walk is the file's.
    assert parse(line(f"y 10 2 1 0 0 {name} 64 {hex_depth} {hex_text} ")) == RefusedXattr(
        10,
        "remove",
        1,
        0,
        0,
        "user.secret",
        False,
        Named("", Walk(64, (b"work", b"/"))),
        at=PARSED,
    )
    for bad in (
        f"x 10 z 1 0 {name} 64 {depth} {text}",
        f"x 10 s 1 0 {name} 64 {depth}",
        f"x 10 s 1 0 nothex 64 {depth} {text}",
        f"y 10 3 30 1 0 {name} 64 -1 {NOWALK} /a",
        f"y 10 1 30 1 0 {name} 64 -1",
    ):
        assert isinstance(parse(line(bad)), Garbled), bad


@pytest.mark.anyio
async def test_tracer_resolves_the_extras() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'sh\0')}")
    drain(route)

    etc_depth, etc = hexwalk("etc")
    shared_depth, shared = walk("note", "_data", "aims-r-shared", "volumes", "docker")
    name = hx(b"user.k".ljust(256, b"\0"))
    s = [
        feed("n 10 l 4 6 127.0.0.1 80"),
        feed(f"u 10 30 4534 64 {etc_depth} {etc} fifo"),
        feed(f"u 10 30 33188 64 -1 {NOWALK} /etc/node"),
        feed(f"q 10 30 -1 1000 64 -1 {NOWALK} /etc/hostname"),
        feed(f"x 10 s 3 0 {name} {VDA1} {shared_depth} {shared}"),
        feed(f"y 10 1 30 3 0 {name} 64 {etc_depth} {etc} passwd"),
        feed(f"x 10 r 0 0 {name} {VDA1} {shared_depth} {shared}"),
    ]
    assert drain(route) == [
        Listen(10, "listen", "inet", "tcp", "127.0.0.1", 80, at=s[0]),
        Ipc(10, "fifo", path="/etc/fifo", errno=30, at=s[1]),
        File(10, "denied", "/etc/node", errno=30, at=s[2]),
        Setattr(10, "/etc/hostname", False, 4 | 64, None, 0, 1000, errno=30, at=s[3]),
        Xattr(10, "set", "/shared/note", "user.k", 3, 0, at=s[4]),
        Xattr(10, "set", "/etc/passwd", "user.k", 3, 0, 30, at=s[5]),
        Xattr(10, "remove", "/shared/note", "user.k", at=s[6]),
    ]
    await tracer.stop()


def test_parse_a_walk_continuation() -> None:
    depth, text = walk(*(f"d{i}" for i in range(12)))
    names = tuple(f"d{i}".encode() for i in range(12))
    assert parse(line(f"w 10 1 {depth} {text}")) == Deeper(10, 1, Walk(0, names), at=PARSED)
    depth, text = walk("d1", "work")
    assert parse(line(f"w 10 0 {depth} {text}")) == Deeper(
        10, 0, Walk(0, (b"d1", b"work", b"/")), at=PARSED
    )
    for bad in (f"w 10 2 {depth} {text}", f"w 10 0 {depth}", f"w 10 0 3 {text}"):
        assert isinstance(parse(line(bad)), Garbled), bad


def test_a_walk_cut_inside_a_volume_maps_to_its_mount() -> None:
    mounts = Mounts.parse(MOUNTINFO)
    deep = tuple(f"d{i}".encode() for i in range(9, 0, -1))
    assert mounts.resolve(Walk(VDA1, (*deep, b"_data", b"aims-r-a1-work", b"volumes"))) == (
        "/work/d1/d2/d3/d4/d5/d6/d7/d8/d9",
        False,
    )
    # One name is not enough: a folder called _data inside the volume would pass for it.
    assert mounts.resolve(Walk(VDA1, (b"f", b"_data"))) == (".../_data/f", True)
    # Nor is a volume of another filesystem.
    assert mounts.resolve(Walk(TMP, (b"f", b"_data", b"aims-r-a1-work"))) == (
        ".../aims-r-a1-work/_data/f",
        True,
    )


@pytest.mark.anyio
async def test_tracer_continues_deep_walks() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'sh\0')}")
    drain(route)

    leaf = [f"d{i}" for i in range(30, 0, -1)]
    first = walk(*leaf[:12])
    second = walk(*leaf[12:24])
    rest = walk(*leaf[24:], "_data", "aims-r-a1-work", "volumes", "docker")
    path = "/work/" + "/".join(f"d{i}" for i in range(1, 31))
    feed(f"w 10 0 {second[0]} {second[1]}")
    feed(f"w 10 0 {rest[0]} {rest[1]}")
    s = feed(f"U 10 {VDA1} {first[0]} {first[1]}")
    # A continuation the next record has no walk for is dropped with it.
    feed(f"w 10 0 {second[0]} {second[1]}")
    signal = feed("S 10 1 15")
    lost = feed(f"U 10 {VDA1} {first[0]} {first[1]}")
    feed(f"w 10 0 {second[0]} {second[1]}")
    feed(f"w 10 0 {rest[0]} {rest[1]}")
    n = ("n", "_data", "aims-r-a1-work", "volumes", "docker")
    moved = feed(rename(10, (VDA1, VDA1), tuple(leaf[:12]), n))
    assert drain(route) == [
        File(10, "delete", path, at=s),
        Signal(10, 1, 15, at=signal),
        File(10, "delete", ".../" + "/".join(reversed(leaf[:12])), partial=True, at=lost),
        File(10, "rename", path, "/work/n", at=moved),
    ]
    await tracer.stop()


@pytest.mark.anyio
async def test_exec_path_at_the_cap_is_partial() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    feed("B 10 /work/" + "a" * STRLEN)
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'sh\0')}")
    (record,) = drain(route)
    assert isinstance(record, Exec)
    assert record.path_partial
    await tracer.stop()


@pytest.mark.anyio
async def test_tracer_reports_sequence_gaps_once() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts([]), {})
    claim(tracer, 99)
    tracer.adopt(route, [1])
    feed = Feed(tracer, cpu=3)
    feed("W 1 /a")
    feed.seq += 5
    feed("W 1 /b")
    for _ in range(70):
        feed("W 1 /c")
    tracer._handle(json.dumps({"type": "lost_events", "data": {"events": 7}}))
    tracer.settle()
    assert losses(route) == [Lost(5, "kernel record gap", (3,), 10, 70)]
    late_tick(tracer, 5_000_000)

    unlocated = Lost(None, "the kernel dropped 2 records no sequence hole located", scope="tracer")
    assert losses(route) == [unlocated]
    assert (tracer.kernel_lost, tracer.located, tracer.unlocated) == (7, 5, 2)
    tracer.settle()
    assert route.queue.empty()
    await tracer.stop()


@pytest.mark.anyio
async def test_a_hole_is_lost_only_in_the_sandbox_whose_stream_it_is_in() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    one = tracer.register(98, Mounts([]), {})
    two = tracer.register(99, Mounts([]), {})
    claim(tracer, 98, CG + 1)
    claim(tracer, 99)
    tracer.adopt(one, [1])
    tracer.adopt(two, [2])
    busy = Feed(tracer, cpu=3)
    busy("W 2 /a")
    busy.seq += 4
    busy("W 2 /b")
    Feed(tracer, cpu=3, cgroup=CG + 1)("W 1 /c")
    stray = Feed(tracer, cpu=3, cgroup=CG + 2)
    stray("W 9 /d")
    stray.seq += 2
    stray("W 9 /e")
    tick(tracer, 1_000_000, 3, 1)
    tick(tracer, 1_000_000, 3, 4)
    late_tick(tracer, 3_000_000)

    own = Lost(2, OWN_GAP, (3,), 1_000_000, 1_000_000, "tracer")
    assert losses(one) == [own]
    assert losses(two) == [Lost(4, "kernel record gap", (3,), 10, 60), own]
    assert (tracer.located, tracer.foreign_lost, tracer.foreign) == (8, 2, 2)
    await tracer.stop()


@pytest.mark.anyio
async def test_a_reused_pid_namespace_drops_the_cgroup_of_the_gone_container() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts([]), {})
    helper = Feed(tracer, cgroup=CG + 1)
    helper(f"E 10 1 1 0 99 1 3 {hx(b'sh\0')}")
    helper("W 10 /a")
    helper.seq += 2
    helper("W 10 /b")
    feed = Feed(tracer)
    feed(f"E 20 1 1 0 99 5 3 {hx(b'sh\0')}")
    late_tick(tracer, 3_000_000)
    assert dict(tracer._cgroups) == {CG: 99}
    assert losses(route) == []
    assert tracer.foreign_lost == 2
    await tracer.stop()


@pytest.mark.anyio
async def test_quiesce_waits_for_the_records_a_reading_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    tracer.alive = True
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'sh\0')}")
    feed("X 10 0 0")
    tracer._counted(f"C 0.5 {count(CG, 0, 3)}")
    quiet = asyncio.create_task(tracer.quiesce(route, 1))
    await asyncio.sleep(0.2)
    assert not quiet.done()
    feed("W 10 /work/late")
    tracer._fed.set()
    async with asyncio.timeout(1):
        await quiet

    # Records that never come hold the close only so long.
    monkeypatch.setattr(tracer_module, "SETTLE_S", 0.1)
    tracer._counted(f"C 0.6 {count(CG, 0, 5)}")
    async with asyncio.timeout(1):
        await tracer.quiesce(route, 1)
    tracer.alive = False
    await tracer.stop()


@pytest.mark.anyio
async def test_unreadable_counts_are_reported_once(caplog: pytest.LogCaptureFixture) -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    with caplog.at_level(logging.WARNING, "aims.sandbox"):
        tracer._counted("C 1.0")
        tracer._counted("C 2.0")
        tracer._counted("C x")
    assert [r.getMessage() for r in caplog.records] == [
        "the kernel's record counts are unreadable; lost last records go unseen",
        "unreadable tracer stream counts: C x",
    ]
    await tracer.stop()


def tick(tracer: Tracer, ts_us: int, cpu: int, seq: int) -> None:
    tracer._handle(json.dumps({"type": "printf", "data": f"Q {ts_us * 1000} {cpu} {seq}\n"}))


@pytest.mark.anyio
async def test_loss_waits_for_its_hole_to_ripen() -> None:
    """Records lost at the end of a burst leave a hole that the cpu's next tick shows. Every cpu
    ticks in phase, a little under a second apart, so the hole ripens two ticks later.
    """
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts([]), {})
    tick(tracer, 1_000_000, 0, 1)
    tick(tracer, 1_000_000, 1, 1)
    tracer._handle(json.dumps({"type": "lost_events", "data": {"events": 3}}))
    tick(tracer, 1_100_000, 1, 5)
    tick(tracer, 2_099_000, 0, 2)
    tracer.settle()
    assert route.queue.empty()
    for n in range(3, 7):
        tick(tracer, 1_100_000 + (n - 1) * 999_000, 0, n)

    assert drain(route) == [Lost(3, OWN_GAP, (1,), 1_000_000, 1_100_000, "tracer")]
    assert (tracer.kernel_lost, tracer.located, tracer.unlocated) == (3, 3, 0)
    tracer._handle(json.dumps({"type": "lost_events", "data": {"events": 2}}))
    tick(tracer, 11_000_000, 0, 7)
    reason = "the kernel dropped 2 records no sequence hole located"
    assert drain(route) == [Lost(None, reason, scope="tracer")]
    await tracer.stop()


def test_sequence_waits_for_late_records() -> None:
    seq = Sequence(window=4)
    assert seq.observe(Stamp(10, 0, 1)) == []
    assert seq.observe(Stamp(40, 0, 4)) == []
    assert seq.observe(Stamp(20, 0, 2)) == []
    assert seq.observe(Stamp(50, 0, 5)) == []
    assert seq.observe(Stamp(60, 0, 6)) == []
    assert seq.observe(Stamp(70, 0, 7)) == [Gap(0, 3, 1, 10, 40)]
    assert seq.observe(Stamp(30, 0, 3)) == []
    assert seq.observe(Stamp(80, 0, 8)) == []


def test_sequence_counts_a_lost_first_record_and_expires_idle_cpus() -> None:
    seq = Sequence()
    assert seq.observe(Stamp(100, 1, 3)) == []
    assert seq.observe(Stamp(5_000, 2, 1)) == []
    assert seq.expire(101) == [Gap(1, 1, 2, None, 100)]
    assert seq.expire(10_000) == []
    assert seq.latest == 5_000


def test_each_cgroup_numbers_its_own_stream() -> None:
    seq = Sequence()
    assert seq.observe(Stamp(10, 0, 1, 5)) == []
    assert seq.observe(Stamp(20, 0, 1, 6)) == []
    assert seq.observe(Stamp(30, 0, 2, 5)) == []
    assert seq.observe(Stamp(40, 0, 4, 6)) == []
    assert seq.expire(1_000) == [Gap(0, 2, 2, 20, 40, 6)]
    assert not seq.pending(5)


def count(cgroup: int, cpu: int, seq: int) -> str:
    """One stream's count as the tracer prints it: the raw key and value bytes in hex."""
    key = cgroup.to_bytes(8, "little") + cpu.to_bytes(8, "little")
    return f"{key.hex()}:{seq.to_bytes(8, 'little').hex()}"


def test_parse_counts_reads_the_raw_keys() -> None:
    # As bpftool dumped them on linuxkit 7.0.14: the tracer's own stream and cgroup 805.
    line = (
        "C 439.52 00000000000000000000000000000000:0700000000000000 "
        "25030000000000000600000000000000:0100000000000000"
    )
    assert parse_counts(line) == (439_520_000, {(0, 0): 7, (805, 6): 1})
    assert parse_counts(f"C 1.5 {count(2**64 - 1, 3, 9)}") == (1_500_000, {(2**64 - 1, 3): 9})
    assert parse_counts("C 439.52") == (439_520_000, {})
    assert parse_counts("C 439.52 2503:01") is None
    assert parse_counts("C 439.52 zz") is None
    assert parse_counts("C x") is None


def test_a_reading_shows_the_last_records_once_their_cpu_has_passed_it() -> None:
    late = LATE_US
    seq = Sequence()
    assert seq.observe(Stamp(10, 0, 1, 5)) == []
    seq.counted(100, {(5, 0): 3, (0, 0): 0})
    assert seq.pending(5)
    assert seq.observe(Stamp(50, 0, 2, 5)) == []
    assert seq.pending(5)
    assert seq.observe(Stamp(100 + late, 0, 1)) == []
    assert seq.observe(Stamp(101 + late, 1, 1)) == []
    assert seq.observe(Stamp(101 + late, 0, 2)) == [Gap(0, 3, 1, 50, 100, 5)]
    assert not seq.pending(5)
    assert seq.observe(Stamp(60, 0, 3, 5)) == []

    # Counted records that arrive in time leave no hole.
    seq.counted(200 + late, {(5, 0): 4})
    assert seq.observe(Stamp(150 + late, 0, 4, 5)) == []
    assert not seq.pending(5)
    assert seq.observe(Stamp(201 + 2 * late, 0, 3)) == []


def test_a_busy_stream_cannot_keep_replacing_an_unmet_reading() -> None:
    late = LATE_US
    seq = Sequence()
    assert seq.observe(Stamp(10, 0, 1, 5)) == []
    seq.counted(100, {(5, 0): 3})
    seq.counted(200, {(5, 0): 5})
    assert seq.observe(Stamp(150, 0, 2, 5)) == []
    assert seq.observe(Stamp(100 + late + 1, 0, 1)) == [Gap(0, 3, 1, 150, 100, 5)]
    # A reading whose records all came gives way to the next one.
    seq.counted(300 + late, {(5, 0): 5})
    assert seq.observe(Stamp(280 + late, 0, 4, 5)) == []
    assert seq.observe(Stamp(290 + late, 0, 5, 5)) == []
    seq.counted(400 + late, {(5, 0): 7})
    assert seq.observe(Stamp(390 + late, 0, 6, 5)) == []
    gap = Gap(0, 7, 1, 390 + late, 400 + late, 5)
    assert seq.observe(Stamp(400 + 2 * late + 1, 0, 2)) == [gap]


def test_streams_the_kernel_stopped_counting_are_forgotten() -> None:
    seq = Sequence()
    assert seq.observe(Stamp(10, 0, 1, 5)) == []
    assert seq.observe(Stamp(10, 0, 1, 6)) == []
    seq.counted(10 + FORGET_US, {(6, 0): 1})
    assert (5, 0) in seq._next
    seq.counted(11 + FORGET_US, {(6, 0): 1})
    assert set(seq._next) == {(6, 0)}


@pytest.mark.anyio
async def test_route_reports_overflow() -> None:
    route = tracer_module.Route(1, Mounts([]), {}, asyncio.Queue(2))
    for pid in range(5):
        route.put(Fork(0, pid, pid, at=Stamp(100 + pid, 0, pid + 1)))
    assert route.overflow == 3
    route.queue.get_nowait()
    route.queue.get_nowait()
    late = Fork(0, 9, 9, at=Stamp(200, 0, 9))
    route.put(late)
    assert [route.queue.get_nowait(), route.queue.get_nowait()] == [
        Lost(3, "audit queue full", (), 102, 104),
        late,
    ]


@pytest.mark.anyio
async def test_env_of_an_exec_never_keeps_an_earlier_exec_tail() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts([]), {})
    feed = Feed(tracer)
    feed("R 0 999")
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'sh\0')}")
    long, short = b"A=1\0OLD=stale\0", b"B=2\0"
    feed(f"G 10 {len(long)} 0 {hx(long)}")
    feed(f"G 10 {len(short)} 0 {hx(short)}")
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'ls\0')}")

    execs = [r for r in drain(route) if isinstance(r, Exec)]
    assert [(e.env, e.env_bytes) for e in execs] == [((), 0), (("B=2",), len(short))]
    await tracer.stop()


@pytest.mark.anyio
async def test_argv_chunks_complete_the_command_line_up_to_the_cap() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts([]), {})
    feed = Feed(tracer)
    feed("R 0 999")
    whole = b"".join(b"a" * 99 + b"\0" for _ in range(10))
    feed(f"i 10 760 {hx(whole[760:])}")
    feed(f"i 10 380 {hx(whole[380:760])}")
    feed(f"E 10 1 1 1000 99 5 {len(whole)} {hx(whole[:380])}")
    # A longer line of an exec whose E was lost leaves no tail on the next one.
    feed(f"i 11 380 {hx(b'x' * 380)}")
    feed(f"i 11 760 {hx(b'old\0')}")
    feed(f"E 11 1 1 1000 99 6 4 {hx(b'new\0')}")
    cut = b"b" * (ARGV_CAP + 100) + b"\0"
    for offset in range(380, ARGV_CAP, 380):
        feed(f"i 12 {offset} {hx(cut[offset : min(offset + 380, ARGV_CAP)])}")
    feed(f"E 12 1 1 1000 99 7 {len(cut)} {hx(cut[:380])}")

    execs = [r for r in drain(route) if isinstance(r, Exec)]
    assert [(e.argv, e.argv_bytes, e.argv_partial) for e in execs] == [
        (("a" * 99,) * 10, len(whole), False),
        (("new",), 4, False),
        (("b" * ARGV_CAP,), len(cut), True),
    ]
    await tracer.stop()


class StuckContainer:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def exec(self, *args: object, **kwargs: object) -> object:
        if self.error is not None:
            raise self.error
        await asyncio.Event().wait()
        raise AssertionError


@pytest.mark.anyio
@pytest.mark.parametrize("container", [StuckContainer(), StuckContainer(OSError("gone"))])
async def test_pmu_probe_failure_leaves_the_tracer_running(
    monkeypatch: pytest.MonkeyPatch, container: StuckContainer
) -> None:
    monkeypatch.setattr(tracer_module, "PMU_S", 0)
    monkeypatch.setattr(execs_module, "GRACE_S", 0.05)
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    await tracer._probe_pmu(cast(Any, container))
    assert tracer.pmu is None


class Created(Exception):
    pass


@pytest.mark.anyio
async def test_the_tracer_container_keeps_three_capabilities_and_no_new_privileges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configs: list[dict[str, Any]] = []

    async def image(docker: object, name: str) -> str:
        return f"aims-{name}:test"

    async def create(docker: object, *, config: dict[str, Any], name: str | None = None) -> None:
        configs.append(config)
        raise Created

    monkeypatch.setattr(tracer_module, "ensure_image", image)
    monkeypatch.setattr(tracer_module, "create_container", create)
    with pytest.raises(Created):
        await Tracer(cast(aiodocker.Docker, None), {}, "t").start()

    def ro(path: str) -> dict[str, Any]:
        return {"Type": "bind", "Source": path, "Target": path, "ReadOnly": True}

    [config] = configs
    assert config["HostConfig"] == {
        "CapDrop": ["ALL"],
        "CapAdd": ["SYS_ADMIN", "BPF", "PERFMON"],
        "SecurityOpt": ["no-new-privileges"],
        "Ulimits": [{"Name": "memlock", "Soft": -1, "Hard": -1}],
        "Mounts": [ro("/sys/kernel/tracing"), ro("/sys/kernel/debug")],
        "PidMode": "host",
        "NetworkMode": "none",
        "LogConfig": {"Type": "none"},
    }


# One reading of bpftrace's fdinfo on 7.0.14-linuxkit with a probe made to recurse: fds 12 and
# 13 hold the programs, 15 and 16 their links.
SKIP_READING = """\
T 1687.99
/proc/6331/fdinfo/12:prog_id:\t3183
/proc/6331/fdinfo/12:recursion_misses:\t1002
/proc/6331/fdinfo/13:prog_id:\t3185
/proc/6331/fdinfo/13:recursion_misses:\t0
/proc/6331/fdinfo/15:prog_id:\t3185
/proc/6331/fdinfo/16:prog_id:\t3183
"""
SKIP_REASON = "kernel skipped tracer probe {}: a run of it was in progress on that cpu"
SHARED_REASON = (
    "kernel skipped tracer probe {}: a BPF map call or BPF program was running on that cpu"
)


def test_parse_skips_reads_program_fds_only() -> None:
    assert parse_skips(SKIP_READING.splitlines()) == (1_687_990_000, {3183: 1002, 3185: 0})
    assert parse_skips(["T x", "/proc/1/fdinfo/3:prog_id:\tnope", "junk"]) == (None, {})


def test_parse_probes_drops_the_probe_index() -> None:
    text = json.dumps(
        [
            {"id": 3136, "type": "tracing", "name": "fentry_vmlinux_security_file_open_9"},
            {"id": 3104, "type": "cgroup_device"},
            {"id": 3173, "type": "perf_event", "name": "interval_s_5_45"},
            {"id": 3180, "name": "tracepoint_sched_sched_process_exit_50"},
        ]
    )
    assert parse_probes(text) == {
        3136: Probe("fentry_vmlinux_security_file_open", "tracing"),
        3173: Probe("interval_s_5", "perf_event"),
        3180: Probe("tracepoint_sched_sched_process_exit", ""),
    }
    assert parse_probes("") == {}
    assert parse_probes("{}") == {}


def test_a_skip_reason_names_the_cause_by_program_type() -> None:
    """A tracepoint or kprobe program shares one guard per cpu with every BPF map call and every
    tracepoint, kprobe or perf event program; a fentry, fexit or raw tracepoint program has a
    guard of its own."""
    for kind in ("tracepoint", "kprobe"):
        probe = Probe("tracepoint_sched_sched_process_exit", kind)
        assert skip_reason(1, probe) == SHARED_REASON.format("tracepoint_sched_sched_process_exit")
    for kind in ("tracing", "raw_tracepoint", "perf_event", ""):
        probe = Probe("fentry_vmlinux_security_file_open", kind)
        assert skip_reason(1, probe) == SKIP_REASON.format("fentry_vmlinux_security_file_open")
    assert skip_reason(7, None) == SKIP_REASON.format("program 7")


def test_parse_preemption() -> None:
    plain = {"preemptible_rcu": False, "mode": None, "preemptible": False, "kernel_preempts": False}
    assert parse_preemption("H 0 0 ") == plain
    assert parse_preemption("H") == plain
    assert parse_preemption("H 0 1 none voluntary (full) lazy")["preemptible"] is False
    # 7.0.0-1019-azure (GitHub's ubuntu-26.04 runner) and 7.0.14-linuxkit: built with lazy
    # preemption, without preemptible RCU or a mode to choose at boot.
    static_lazy = parse_preemption("H 0 1 ")
    assert static_lazy == {
        "preemptible_rcu": False,
        "mode": None,
        "preemptible": False,
        "kernel_preempts": True,
    }
    full = {"preemptible_rcu": True, "mode": None, "preemptible": True, "kernel_preempts": True}
    assert parse_preemption("H 1 1 ") == full
    lazy = parse_preemption("H 1 1 full (lazy)")
    assert lazy == {
        "preemptible_rcu": True,
        "mode": "lazy",
        "preemptible": True,
        "kernel_preempts": True,
    }
    voluntary = parse_preemption("H 1 1 none (voluntary) full lazy")
    assert voluntary["preemptible"] is False
    assert voluntary["kernel_preempts"] is False


@pytest.mark.anyio
async def test_a_kernel_that_preempts_probes_is_recorded_without_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    preemption = parse_preemption("H 1 1 ")
    with caplog.at_level(logging.INFO, "aims.sandbox"):
        tracer._set_preemption(preemption)
    assert tracer.preemption == preemption
    assert [r.levelno for r in caplog.records] == [logging.INFO]


@pytest.mark.anyio
async def test_skipped_probe_runs_are_lost_in_every_sandbox() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    one = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    two = tracer.register(77, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    tracer.clock = (1_000_000, 0)
    tracer._probes = {
        3183: Probe("fentry_vmlinux_strncpy_from_kernel_nofault", "tracing"),
        3185: Probe("tracepoint_sched_sched_process_exit", "tracepoint"),
    }
    tracer._skipped(*parse_skips(SKIP_READING.splitlines()))
    reason = SKIP_REASON.format("fentry_vmlinux_strncpy_from_kernel_nofault")
    first = [Lost(1002, reason, (), 1_000_000, 1_687_990_000, "tracer")]
    assert drain(one) == first
    assert drain(two) == first

    # A reading that arrives after a newer one reports nothing; the next, the runs since.
    tracer._skipped(1_600_000_000, {3183: 900})
    tracer._skipped(1_688_990_000, {3183: 1010, 3185: 2})
    window = (1_687_990_000, 1_688_990_000)
    assert drain(one) == [
        Lost(8, reason, (), *window, "tracer"),
        Lost(2, SHARED_REASON.format("tracepoint_sched_sched_process_exit"), (), *window, "tracer"),
    ]
    assert tracer.skipped == 1012
    assert tracer._skips == {3183: 1010, 3185: 2}
    await tracer.stop()


@pytest.mark.anyio
async def test_skipped_probe_runs_are_lost_in_a_sandbox_only_from_when_it_registered() -> None:
    """A sandbox that registered midway through the window gets it from then; one that
    registered after it ended gets none of it."""
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    tracer._skips_ts = 1_000_000
    early = tracer.register(97, Mounts([]), {})
    tick(tracer, 1_500_000, 0, 1)
    midway = tracer.register(98, Mounts([]), {})
    tick(tracer, 2_500_000, 0, 2)
    after = tracer.register(99, Mounts([]), {})
    tracer._skipped(2_000_000, {3183: 5})

    reason = SKIP_REASON.format("program 3183")
    assert drain(early) == [Lost(5, reason, (), 1_000_000, 2_000_000, "tracer")]
    assert drain(midway) == [Lost(5, reason, (), 1_500_000, 2_000_000, "tracer")]
    assert drain(after) == []
    await tracer.stop()


@pytest.mark.anyio
async def test_a_tracer_hole_is_lost_in_a_sandbox_only_from_when_it_registered() -> None:
    """A hole in the tracer's own stream, which may hide any sandbox's OOM kill."""
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    early = tracer.register(97, Mounts([]), {})
    tick(tracer, 1_000_000, 0, 1)
    tick(tracer, 1_000_000, 1, 1)
    tick(tracer, 1_050_000, 2, 1)
    midway = tracer.register(98, Mounts([]), {})
    tick(tracer, 1_100_000, 1, 5)
    tick(tracer, 2_099_000, 0, 2)
    after = tracer.register(99, Mounts([]), {})
    for n in range(3, 7):
        tick(tracer, 1_100_000 + (n - 1) * 999_000, 0, n)

    assert drain(early) == [Lost(3, OWN_GAP, (1,), 1_000_000, 1_100_000, "tracer")]
    assert drain(midway) == [Lost(3, OWN_GAP, (1,), 1_050_000, 1_100_000, "tracer")]
    assert drain(after) == []
    assert tracer.located == 3
    await tracer.stop()


@pytest.mark.anyio
async def test_an_unexplained_drop_is_lost_only_in_sandboxes_registered_by_its_report() -> None:
    """bpftrace reports a drop where it reads the records' place in the stream, which a sandbox
    that registered later would not have got. The drop is judged seconds after that."""
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    early = tracer.register(97, Mounts([]), {})
    tick(tracer, 1_000_000, 0, 1)
    tracer._handle(json.dumps({"type": "lost_events", "data": {"events": 2}}))
    same = tracer.register(98, Mounts([]), {})
    tick(tracer, 1_500_000, 0, 2)
    after = tracer.register(99, Mounts([]), {})
    tick(tracer, 6_000_000, 0, 3)

    lost = Lost(None, "the kernel dropped 2 records no sequence hole located", scope="tracer")
    assert drain(early) == [lost]
    assert drain(same) == [lost]
    assert drain(after) == []
    assert tracer.unlocated == 2
    await tracer.stop()


@pytest.mark.anyio
async def test_an_unexplained_drop_reaches_a_sandbox_registered_as_skips_ran_ahead() -> None:
    """A sandbox's start counts from a skip reading that is ahead of the stream, and so does the
    time of a drop reported after it registered."""
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    tick(tracer, 1_000_000, 0, 1)
    tracer._skips_ts = 2_000_000
    early = tracer.register(97, Mounts([]), {})
    tracer._handle(json.dumps({"type": "lost_events", "data": {"events": 2}}))
    tick(tracer, 6_000_000, 0, 2)

    reason = "the kernel dropped 2 records no sequence hole located"
    assert drain(early) == [Lost(None, reason, scope="tracer")]
    await tracer.stop()


@pytest.mark.anyio
@pytest.mark.parametrize("container", [StuckContainer(), StuckContainer(OSError("gone"))])
async def test_a_failed_skip_reading_leaves_the_close_alone(
    monkeypatch: pytest.MonkeyPatch, container: StuckContainer
) -> None:
    monkeypatch.setattr(tracer_module, "SKIPS_S", 0)
    monkeypatch.setattr(execs_module, "GRACE_S", 0.05)
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    tracer.alive = True
    tracer._bpftrace = 5
    tracer._container = cast(Any, container)
    async with asyncio.timeout(2):
        await tracer.quiesce(route, 1)
    assert route.queue.empty()
    tracer.alive = False
    tracer._container = None
    await tracer.stop()


ADDRSPACE = [
    "/tmp/trace.bt:519:100-102: WARNING: Addrspace mismatch",
    "tracepoint:syscalls:sys_enter_fadvise64_64 /@sandbox[cgroup] && (int64)args.advice == 4/ {",
    "                                                                ~~",
    "/tmp/trace.bt:521:46-47: WARNING: Addrspace mismatch",
    "  if ((int64)args.fd >= 0 && (uint64)args.fd < (uint64)$fdt->max_fds) {",
    "                                              ~",
]


@pytest.mark.anyio
async def test_known_compile_warnings_stay_out_of_the_terminal(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    with caplog.at_level(logging.DEBUG, logger="aims.sandbox"):
        for text in [*ADDRSPACE, "/tmp/trace.bt:9:1-2: WARNING: something new", "x", "~", "else"]:
            tracer._handle(text)
    loud = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    quiet = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert loud == [
        "tracer: /tmp/trace.bt:9:1-2: WARNING: something new",
        "tracer: x",
        "tracer: ~",
        "tracer: else",
    ]
    assert quiet == [f"tracer: {t}" for t in ADDRSPACE]


@pytest.mark.anyio
async def test_failed_helper_calls_are_counted_and_each_kind_logged_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")

    def failed(helper: str, line: int) -> str:
        doc = {"type": "helper_error", "helper": helper, "retcode": -2, "line": line, "msg": "m"}
        return json.dumps(doc)

    with caplog.at_level(logging.WARNING, "aims.sandbox"):
        for text in [failed("map_delete_elem", 9), failed("map_delete_elem", 9)]:
            tracer._handle(text)
        tracer._handle(failed("map_update_elem", 9))
    assert tracer.helper_errors == 3
    assert [r.getMessage() for r in caplog.records] == [
        "tracer: map_delete_elem failed (-2) at line 9: m",
        "tracer: map_update_elem failed (-2) at line 9: m",
    ]
    assert tracer._sequence.latest == 0
    await tracer.stop()


@pytest.mark.anyio
async def test_a_known_warning_does_not_hide_an_error_after_it() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    tracer._handle(ADDRSPACE[0])
    tracer._handle("/tmp/trace.bt:7:1-2: ERROR: unknown function")
    with pytest.raises(tracer_module.TracerError, match="unknown function"):
        await tracer._ready


class SilentTrace:
    """A trace exec whose bpftrace never prints its header."""

    def start(self, detach: bool = False) -> object:
        class Opening:
            async def __aenter__(self) -> object:
                return SilentTrace()

        return Opening()

    async def read_out(self) -> object:
        await asyncio.Event().wait()
        raise AssertionError

    async def close(self) -> None:
        pass


class TracerContainer:
    async def start(self) -> None:
        pass

    async def exec(self, *args: object, **kwargs: object) -> SilentTrace:
        return SilentTrace()

    async def delete(self, force: bool = False) -> None:
        pass


class TracerContainers:
    async def create(self, **kwargs: object) -> TracerContainer:
        return TracerContainer()


class TracerDocker:
    containers = TracerContainers()


@pytest.mark.anyio
@pytest.mark.parametrize("cut", ["cancel", "timeout"])
async def test_a_start_cut_short_leaves_no_unread_error(
    monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    async def image(*args: object) -> str:
        return "tracer"

    monkeypatch.setattr(tracer_module, "ensure_image", image)
    monkeypatch.setattr(tracer_module, "READY_S", 0.05 if cut == "timeout" else 60)
    loop = asyncio.get_running_loop()
    handler = loop.get_exception_handler()
    errors: list[str] = []
    loop.set_exception_handler(lambda _, context: errors.append(context["message"]))
    try:
        tracer = Tracer(cast(aiodocker.Docker, TracerDocker()), {}, "t")
        start = asyncio.create_task(tracer.start())
        await asyncio.sleep(0.01)
        if cut == "cancel":
            start.cancel()
        with pytest.raises(asyncio.CancelledError if cut == "cancel" else TimeoutError):
            await start
        assert tracer._container is None
        del tracer, start
        for _ in range(3):
            gc.collect()
            await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(handler)
    assert errors == []


@pytest.mark.anyio
async def test_a_line_the_handler_fails_on_costs_one_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    route = tracer.register(99, Mounts.parse(MOUNTINFO), SYSCALLS["aarch64"])
    feed = Feed(tracer)
    feed("R 0 999")
    feed(f"E 10 1 1 1000 99 5 3 {hx(b'sh\0')}")
    drain(route)
    real = tracer_module.parse

    def parse_or_fail(text: str) -> object:
        if "/work/bad" in text:
            raise RuntimeError("boom")
        return real(text)

    monkeypatch.setattr(tracer_module, "parse", parse_or_fail)
    tracer._feed(line("W 10 /work/bad", Stamp(30_000, 0, 3, CG)).encode())
    tracer._feed(line("W 10 /work/good", Stamp(40_000, 0, 4, CG)).encode())

    assert drain(route) == [
        Lost(1, UNHANDLED, scope="tracer"),
        File(10, "write", "/work/good", at=Stamp(40, 0, 4, CG)),
    ]
    assert tracer.unhandled == 1
    await tracer.stop()


@pytest.mark.anyio
async def test_a_cancel_while_the_tracer_stops_is_raised_once_it_has_stopped() -> None:
    tracer = Tracer(cast(aiodocker.Docker, None), {}, "t")
    ending, release = asyncio.Event(), asyncio.Event()

    async def read() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            ending.set()
            await release.wait()
            raise

    reader = tracer._reader = asyncio.create_task(read())
    await asyncio.sleep(0)
    stop = asyncio.create_task(tracer.stop())
    await ending.wait()
    stop.cancel()
    await asyncio.sleep(0)
    assert not stop.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await stop
    assert reader.done()


@pytest.mark.anyio
async def test_a_cancel_while_an_imds_server_closes_still_removes_its_container() -> None:
    from aims.sandbox.imds import ImdsServer

    entered, release = asyncio.Event(), asyncio.Event()
    calls: list[str] = []

    class Container:
        async def stop(self, t: int) -> None:
            entered.set()
            await release.wait()
            calls.append("stop")

        async def delete(self, force: bool) -> None:
            calls.append("delete")

    follower = asyncio.create_task(asyncio.sleep(0))
    closing = asyncio.Event()
    server = ImdsServer(
        cast(aiodocker.Docker, None), cast(Any, Container()), "log", follower, closing
    )
    close = asyncio.create_task(server.close())
    await entered.wait()
    close.cancel()
    await asyncio.sleep(0)
    assert not close.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await close
    assert calls == ["stop", "delete"]
    assert closing.is_set()


def test_an_attach_error_names_the_crowd() -> None:
    assert ATTACH_FAILED.search("ERROR: Error attaching probe: fexit:vmlinux:filename_lookup")
    assert ATTACH_FAILED.search("ERROR: Error attaching probe: fentry:vmlinux:filename_lookup")
    assert ATTACH_FAILED.search("ERROR: Error attaching probe: tracepoint:sched:sched_process_exit")
    assert not ATTACH_FAILED.search("ERROR: unknown function")
    assert crowd(1).startswith("1 other AIMS tracer runs on this Docker host; ")
    assert crowd(11) == (
        "11 other AIMS tracers run on this Docker host; the kernel caps the probes on one kernel"
        f" function or tracepoint, which leaves room for about {TRACERS_PER_HOST} tracers per host"
    )
    assert TRACERS_PER_HOST == 12


ATTACH_ERROR = b"ERROR: Error attaching probe: fexit:vmlinux:filename_lookup\n"


class FailingTrace:
    """A trace exec whose bpftrace cannot attach a probe."""

    def __init__(self) -> None:
        self.said = [SimpleNamespace(stream=2, data=ATTACH_ERROR)]

    def start(self, detach: bool = False) -> object:
        trace = self

        class Opening:
            async def __aenter__(self) -> object:
                return trace

        return Opening()

    async def read_out(self) -> object:
        return self.said.pop(0) if self.said else None

    async def close(self) -> None:
        pass


class CrowdedContainer:
    id = "own"

    async def start(self) -> None:
        pass

    async def exec(self, *args: object, **kwargs: object) -> FailingTrace:
        return FailingTrace()

    async def delete(self, force: bool = False) -> None:
        pass


class CrowdedContainers:
    def __init__(self, running: tuple[str, ...] | Exception) -> None:
        self.running = running
        self.filters: object = None

    async def create(self, **kwargs: object) -> CrowdedContainer:
        return CrowdedContainer()

    async def list(self, *, filters: str) -> tuple[object, ...]:
        self.filters = json.loads(filters)
        if isinstance(self.running, Exception):
            raise self.running
        return tuple(SimpleNamespace(id=i) for i in self.running)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("running", "hint"),
    [
        (("own", "a", "b"), " (2 other AIMS tracers run on this Docker host; "),
        (("own",), None),
        (aiodocker.DockerError(500, "down"), None),
    ],
)
async def test_a_tracer_that_cannot_attach_counts_the_other_tracers(
    monkeypatch: pytest.MonkeyPatch, running: tuple[str, ...] | Exception, hint: str | None
) -> None:
    async def image(*args: object) -> str:
        return "tracer"

    monkeypatch.setattr(tracer_module, "ensure_image", image)
    containers = CrowdedContainers(running)
    tracer = Tracer(cast(aiodocker.Docker, SimpleNamespace(containers=containers)), {}, "t")
    with pytest.raises(tracer_module.TracerError) as caught:
        await tracer.start()

    text = str(caught.value)
    assert text.startswith(ATTACH_ERROR.decode().strip())
    if hint is None:
        assert text == ATTACH_ERROR.decode().strip()
    else:
        assert hint in text
        assert caught.value.__cause__ is not None
        assert str(caught.value.__cause__) == ATTACH_ERROR.decode().strip()
    assert containers.filters == {
        "label": ["aims.managed=1", "aims.role=tracer"],
        "status": ["running"],
    }
    assert tracer._container is None
