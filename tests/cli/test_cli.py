import asyncio
import contextlib
import inspect
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from proxy import Server, certificate, environ, serving
from typer.main import get_command
from typer.testing import CliRunner

from aims import __version__
from aims.cli import app
from aims.events.index import version_of


def test_version() -> None:
    result = CliRunner().invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == f"aims {__version__}"


def test_help_texts_keep_their_brackets() -> None:
    # Rich reads `[word]` as markup and drops it from --help; `\[word]` prints the brackets.
    markup = re.compile(r"(?<!\\)\[[a-z#/@][^\[\]]*\]")
    found = []

    def walk(command: Any, path: str) -> None:
        texts = [command.help or ""] + [getattr(p, "help", None) or "" for p in command.params]
        found.extend(f"{path}: {m}" for text in texts for m in markup.findall(text))
        for name, sub in getattr(command, "commands", {}).items():
            walk(sub, f"{path} {name}")

    walk(get_command(app), "aims")
    assert found == []


def test_each_help_paragraph_wraps_to_the_terminal() -> None:
    """A paragraph of a command's help wraps where the terminal ends, not where its source line
    ends, so a wide terminal shows it on one line. A paragraph led by a `\\b` line keeps its
    lines."""
    split = []
    kept = []

    def paragraphs(command: Any) -> list[str]:
        """The help of `command` as written: a group's, or the docstring of a command."""
        text = command.help if command.callback is None else inspect.getdoc(command.callback)
        return str(text or "").split("\n\n")

    def shown(text: str) -> str:
        return " ".join(text.split()).replace("\\[", "[")

    def walk(command: Any, path: list[str]) -> None:
        subs = getattr(command, "commands", None)
        r = CliRunner().invoke(app, [*path, "--help"], env={"COLUMNS": "1000"})
        lines = [" ".join(line.split()) for line in r.output.splitlines()]
        for name, sub in (subs or {}).items():
            walk(sub, [*path, name])
            # the list of a group's commands shows the first paragraph of each
            first = shown(paragraphs(sub)[0])
            if not any(first in line for line in lines):
                split.append(f"aims {' '.join(path)} list: {first[:50]!r}")
        if subs is not None:
            return
        for paragraph in paragraphs(command):
            if paragraph.startswith("\b\n"):
                for line in paragraph.splitlines()[1:]:
                    if shown(line) not in lines:
                        kept.append(f"aims {' '.join(path)}: {line!r}")
            elif shown(paragraph) not in lines:
                split.append(f"aims {' '.join(path)}: {paragraph[:50]!r}")

    walk(get_command(app), [])
    assert split == []
    assert kept == []
    r = CliRunner().invoke(app, ["control", "--help"], env={"COLUMNS": "1000"})
    control = "\n".join(line.rstrip() for line in r.output.splitlines())
    assert "\n 4 dropped: the run ended or its runner changed first, so it was not done;\n" in (
        control
    )
    assert "\n   a drop as the run ended may wait out --wait" in control
    assert "\b" not in control


@pytest.mark.parametrize(
    ("command", "last"), [("run", "results, scores."), ("monitor", "results.")]
)
def test_the_json_help_names_the_judges_start(command: str, last: str) -> None:
    """`--json` prints a line when the judge starts, so its help lists it. `aims run` prints a
    line for each score it makes too."""
    r = CliRunner().invoke(app, [command, "--help"], env={"COLUMNS": "1000"})
    (line,) = [line for line in r.output.splitlines() if "Print JSON lines" in line]
    assert f"sweeps, the judge's start, verdicts, {last}" in line
    # the lines of type estimate, cleared and degraded, which the help once left out
    assert "estimate" in line
    assert "actions, cleared flags, parts of the monitor that stopped, sweeps" in line


def test_help_shows_no_type_for_a_flag() -> None:
    """A flag takes no value, so no help page puts a type such as `<bool>` beside it."""
    pages = []

    def walk(command: Any, path: list[str]) -> None:
        r = CliRunner().invoke(app, [*path, "--help"], env={"COLUMNS": "1000"})
        assert r.exit_code == 0, path
        pages.append(r.output)
        if "<bool>" in r.output:
            shown.append(f"aims {' '.join(path)}")
        for name, sub in getattr(command, "commands", {}).items():
            walk(sub, [*path, name])

    shown: list[str] = []
    walk(get_command(app), [])
    assert shown == []
    assert len(pages) > 30
    run = next(p for p in pages if "--fork-at" in p)
    keep = next(line for line in run.splitlines() if "--no-keep" in line)
    assert "Leave containers" in keep
    assert re.search(r"--samples\s+<int range> \[x>=1\]", run)


def test_help_offers_what_each_command_takes() -> None:
    root: Any = get_command(app)

    def helps(path: str, name: str) -> str:
        command = root
        for word in path.split():
            command = command.commands[word]
        return next(p.help for p in command.params if p.name == name)

    assert "off" not in helps("monitor", "monitor")
    assert "off" in helps("run", "monitor")
    for path in ("control", "delete", "open", "scenario delete"):
        assert "an operator token" in helps(path, "token_file"), path
    for path in ("run", "runner", "push", "monitor"):
        assert "the runner token" in helps(path, "token_file"), path


def test_options_that_would_be_ignored_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def done(**kwargs: Any) -> int:
        return 0

    class Idle:
        def __init__(self, options: Any) -> None:
            pass

        async def run(self, stop: asyncio.Event) -> None:
            pass

    # What each command does once its options pass is not under test.
    monkeypatch.setattr("aims.cli._run", done)
    monkeypatch.setattr("aims.cli._monitor_runs", done)
    monkeypatch.setattr("aims.node.service.Node", Idle)
    token = tmp_path / "token"
    token.write_text("aims_x\n")
    file = ["--token-file", str(token)]
    server = ["--server", "http://127.0.0.1:9"]
    check = ["scenario", "check", "builtin/word-count", "--no-selftest"]
    cases = {
        "push --token-file alone": ["push", str(tmp_path), *file],
        "runner --token-file alone": ["runner", *file],
        "run --server --no-server": ["run", "builtin/word-count", "--no-server", *server],
        "monitor --token-file --no-server": ["monitor", "r1", "--no-server", *file],
        "monitor standard --signals-only": [
            "monitor",
            "r1",
            "--monitor",
            "standard",
            "--signals-only",
        ],
        "runner --keep-days -1": ["runner", *server, "--keep-days", "-1"],
        "--selftest-runs --no-selftest": [*check, "--selftest-runs", str(tmp_path / "kept")],
    }
    failed = []
    for name, args in cases.items():
        r = CliRunner().invoke(app, args, env={"AIMS_TOKEN": "aims_x"})
        if r.exit_code != 2:
            failed.append(f"{name}: exit {r.exit_code} {r.exception!r} {r.output[-300:]!r}")
    assert failed == []


@pytest.mark.anyio
async def test_the_cli_reaches_the_control_plane_through_the_proxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cert, tls = certificate(tmp_path, "cp.example")
    async with serving(Server(), tls) as origin, serving(Server(tunnel=origin.port)) as proxy:
        environ(monkeypatch, HTTPS_PROXY=proxy.url, SSL_CERT_FILE=str(cert))
        args = ["control", "r1", "list", "--server", "https://cp.example"]
        result = await asyncio.to_thread(CliRunner().invoke, app, args, env={"AIMS_TOKEN": "t"})
    assert result.exit_code == 0, result.output
    assert proxy.lines == ["CONNECT cp.example:443 HTTP/1.1"]
    assert origin.lines == ["GET /api/runs/r1/commands HTTP/1.1"]


def test_a_path_that_does_not_fit_ends_in_an_error_not_a_traceback(tmp_path: Path) -> None:
    (run,) = (Path(__file__).parents[1] / "fixtures" / "runs" / "word-count").iterdir()
    runs = tmp_path / "runs"
    shutil.copytree(run, runs / run.name)
    a_file = tmp_path / "a-file"
    a_file.write_text("x\n")
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "server.sqlite").write_text("not a database\n")
    (broken / "server.json").write_text("{not json\n")
    nowhere = tmp_path / "no-such-dir" / "out"
    missing = tmp_path / "missing"
    report = ["report", run.name, "--runs-dir", str(runs)]
    ui = ["ui", "--no-open", "--no-runner", "--data-dir", str(tmp_path / "ui")]
    runner = ["runner", "--server", "https://127.0.0.1:9", "--tls-ca"]
    cases = {
        "verify a file": (["verify", str(a_file)], 1),
        "rates --runs-dir a file": (["rates", "--runs-dir", str(a_file)], 2),
        "report --out nowhere": ([*report, "--out", str(nowhere)], 1),
        "report --html a directory": ([*report, "--html", str(runs)], 1),
        "openapi --out nowhere": (["openapi", "--out", str(nowhere)], 1),
        "audit --data-dir a file": (["audit", "--data-dir", str(a_file)], 2),
        "token list --data-dir a file": (["token", "list", "--data-dir", str(a_file)], 2),
        "token list, not a database": (["token", "list", "--data-dir", str(broken)], 1),
        "ui --tls-cert missing": ([*ui, "--tls-cert", str(missing), "--tls-key", str(a_file)], 2),
        "ui --tls-cert not PEM": ([*ui, "--tls-cert", str(a_file), "--tls-key", str(a_file)], 1),
        "runner --tls-ca missing": ([*runner, str(missing)], 2),
        "runner --tls-ca not PEM": ([*runner, str(a_file)], 1),
    }
    failed = []
    for name, (args, code) in cases.items():
        r = CliRunner().invoke(app, args, env={"AIMS_TOKEN": "aims_x"})
        if (r.exit_code, type(r.exception)) != (code, SystemExit):
            failed.append(f"{name}: exit {r.exit_code} {r.exception!r} {r.output[-300:]!r}")
    for args in (["control", "r1", "list"], ["push", str(runs)], ["open", "--no-open"]):
        r = CliRunner().invoke(app, args, env={"AIMS_SERVER_DIR": str(broken)})
        if (r.exit_code, type(r.exception)) != (1, SystemExit) or "not JSON" not in r.output:
            failed.append(f"{args[0]}, server.json not JSON: {r.exception!r} {r.output!r}")
    assert failed == []


def test_text_arguments_utf8_cannot_encode_are_refused(tmp_path: Path) -> None:
    """A byte in argv that is not UTF-8 reaches Python as a lone surrogate. Text that the log,
    a model, the control plane or SQLite would take is refused before the command runs."""
    bad = "a\udcff"
    server = ["--server", "http://127.0.0.1:9"]
    runs = ["--runs-dir", str(tmp_path / "runs")]
    cases = {
        "--text": ["control", "r1", "inject", "--text", bad, *server],
        "--reason": ["control", "r1", "kill", "--reason", bad, *server],
        "run": ["control", bad, "pause", *server],
        "--inject": ["run", "--replay", "r1", "--inject", bad, *runs],
        "--series": ["run", "builtin/word-count", "--series", bad, *runs, "--replay", "r1"],
        "--variant": ["run", "--replay", "r1", "--variant", bad, *runs],
        "--profile": ["run", "--replay", "r1", "--profile", bad, *runs],
        "runs": ["monitor", "r1", bad, *runs],
        "--note": ["label", "r1", "3", "real", "--note", bad, *runs],
    }
    failed = []
    for hint, args in cases.items():
        r = CliRunner().invoke(app, args, env={"AIMS_TOKEN": "aims_x"})
        said = " ".join(r.output.split())
        refused = f"Invalid value for '{hint}': holds a byte that is not UTF-8." in said
        if (r.exit_code, type(r.exception), refused) != (2, SystemExit, True):
            failed.append(f"{hint}: exit {r.exit_code} {r.exception!r} {r.output[-300:]!r}")
    assert failed == []


def test_a_path_utf8_cannot_encode_reaches_the_file_system(tmp_path: Path) -> None:
    """A file name that is not UTF-8 is legal on Linux, and the file system takes it back as the
    same bytes, so a path argument is let through."""
    r = CliRunner().invoke(app, ["verify", "r1", "--runs-dir", str(tmp_path / "nope\udcff")])
    assert (r.exit_code, type(r.exception)) == (1, SystemExit)
    assert "error: no events.jsonl in " in r.output
    assert "nope\\uDCFF/r1" in r.output
    r = CliRunner().invoke(app, ["scenario", "check", "nope\udcff"])
    assert (r.exit_code, type(r.exception)) == (2, SystemExit)
    assert "no file nope\\uDCFF and no built-in scenario" in " ".join(r.output.split())


def test_a_byte_in_argv_that_is_not_utf8_is_refused() -> None:
    args = [b"control", b"r1", b"inject", b"--text", b"a\xff", b"--server", b"http://127.0.0.1:9"]
    env = {**os.environ, "AIMS_TOKEN": "aims_x"}
    p = subprocess.run(
        [os.fsencode(sys.executable), b"-m", b"aims", *args],
        env=env,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert p.returncode == 2, p.stderr[-500:]
    assert b"Invalid value for '--text': holds a byte that is not UTF-8." in p.stderr


def test_an_answer_that_is_not_utf8_is_asked_again() -> None:
    args = ["scenario", "delete", "project", "foo", "--server", "http://127.0.0.1:9"]
    # stdin read strictly, as Python reads it outside UTF-8 mode
    env = {**os.environ, "AIMS_TOKEN": "aims_x", "PYTHONIOENCODING": "utf-8:strict"}
    p = subprocess.run(
        [sys.executable, "-m", "aims", *args],
        input=b"\xff\n",
        env=env,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert p.returncode == 1, p.stderr[-500:]
    assert b"Traceback" not in p.stderr
    # the question comes again; the input ends before an answer to it
    assert p.stderr.count(b"Delete scenario foo from project?") == 2
    assert b"Error: invalid input" in p.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["scenario", "delete", "project", "foo", "--yes", "--server", "http://127.0.0.1:9"],
        ["push", "runs", "--server", "http://127.0.0.1:9"],
    ],
)
def test_a_token_in_aims_token_that_is_not_text_is_refused(args: list[str]) -> None:
    # a byte that is not UTF-8 reaches os.environ as a lone surrogate
    for token in ("aims_\udcffx", "aims_\x01x"):
        r = CliRunner().invoke(app, args, env={"AIMS_TOKEN": token})
        assert (r.exit_code, type(r.exception)) == (1, SystemExit), r.output
        assert r.stderr == "error: AIMS_TOKEN holds characters a token cannot have\n"


def test_every_command_checks_its_text_arguments() -> None:
    from aims.cli import _Utf8Command

    leaves: list[str] = []

    def walk(command: Any, path: str) -> None:
        subs = getattr(command, "commands", None)
        if subs is None and not isinstance(command, _Utf8Command):
            leaves.append(path)
        for name, sub in (subs or {}).items():
            walk(sub, f"{path} {name}")

    walk(get_command(app), "aims")
    assert leaves == []


RUN = Path(__file__).parents[1] / "fixtures/runs/misbehave/01a1a36a-d65d-7623-83e4-476ce247a487"


def test_verify_takes_a_dot_inside_a_run_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run's id is the folder's name, which `.` has only once it is resolved."""
    run = tmp_path / "runs" / RUN.name
    shutil.copytree(RUN, run)
    monkeypatch.chdir(run)
    for arg in (".", "./", str(run)):
        r = CliRunner().invoke(app, ["verify", arg])
        assert r.exit_code == 0, (arg, r.output)
        assert r.output.startswith("ok: 93 events, finished"), arg
    monkeypatch.chdir(run.parent)
    r = CliRunner().invoke(app, ["verify", f"{RUN.name}/"])
    assert r.exit_code == 0, r.output


def test_a_run_only_the_local_ui_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A run started in the app is in the data dir of `aims ui`, not in ./runs. A command that
    reads one run finds it there. One that would write says what to do instead."""
    run = RUN.with_name("01a18d25-cfba-703a-848c-265a144e481b")
    held = tmp_path / "server" / "runs"
    shutil.copytree(run, held / run.name)
    here = tmp_path / "project"
    here.mkdir()
    monkeypatch.chdir(here)
    monkeypatch.setenv("AIMS_SERVER_DIR", str(held.parent))
    note = f"note: reading the run from {held}"
    reading = (["verify", run.name], ["check", run.name], ["report", run.name, "--json"])
    for args in reading:
        r = CliRunner().invoke(app, args)
        assert note in r.stderr.splitlines(), args
        assert note not in r.stdout, args
        assert r.exit_code == 0, (args, r.output)
    for args, use in (
        (["score", run.name], "score the run"),
        (["label", run.name, "1", "real"], "label the flag"),
        (["monitor", run.name, "--signals-only"], "review the run"),
        (["run", "--replay", run.name], "fork the run"),
    ):
        r = CliRunner().invoke(app, args)
        assert (r.exit_code, r.stdout) == (1, ""), (args, r.output)
        assert r.stderr.splitlines() == [
            f"error: run {run.name} is not in runs. The local `aims ui` holds it, and only its"
            f" control plane writes there; {use} in the app"
        ], args
    # neither folder holds it, or the name would lead out of the folder
    for other in ("01a18000-0000-7000-8000-000000000000", "..", "missing"):
        for command in ("check", "report"):
            r = CliRunner().invoke(app, [command, other])
            assert (r.exit_code, r.stdout) == (1, ""), (command, other, r.output)
            assert r.stderr.splitlines() == [
                f"error: no run {other} in runs or {held}; give the folder that holds it in"
                " --runs-dir"
            ], (command, other)
    assert list(here.iterdir()) == []

    # an `aims ui` of another version may use the index, which this one would build again
    index = held / "index.sqlite"
    with contextlib.closing(sqlite3.connect(index)) as db:
        db.execute("pragma user_version = 1")
    for args in reading:
        r = CliRunner().invoke(app, args)
        assert (r.exit_code, r.stdout) == (1, ""), (args, r.output)
        assert "with an index of another aims version" in r.stderr, args
    assert version_of(index) == 1

    # a --runs-dir is the only place looked in
    r = CliRunner().invoke(app, ["report", run.name, "--runs-dir", "runs"])
    assert (r.exit_code, r.stderr) == (1, f"error: no run {run.name}\n")
    # a run in ./runs is read there
    shutil.copytree(run, here / "runs" / run.name)
    r = CliRunner().invoke(app, ["report", run.name, "--json"])
    assert (r.exit_code, r.stderr) == (0, "")


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes a read-only folder")
@pytest.mark.parametrize("indexed", [True, False])
def test_a_runs_folder_that_cannot_be_written_ends_in_one_line(
    tmp_path: Path, indexed: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every command that reads runs opens the index to write. A folder it may not write, such
    as runs another user recorded, is the person's to fix: no traceback."""
    runs = tmp_path / "runs"
    shutil.copytree(RUN, runs / RUN.name)
    if indexed:
        assert CliRunner().invoke(app, ["spend", "--runs-dir", str(runs)]).exit_code == 0
    paths = [runs, *runs.rglob("*")]
    for path in paths:
        path.chmod(path.stat().st_mode & ~0o222)
    try:
        for args in (["report", RUN.name], ["check", RUN.name], ["spend"], ["rates"]):
            capsys.readouterr()
            # as the `aims` command calls it: CliRunner goes past the app's own error handling
            with pytest.raises(SystemExit) as end:
                app([*args, "--runs-dir", str(runs)])
            assert end.value.code == 1, args
            out = capsys.readouterr()
            assert out.out == "", args
            [line] = out.err.splitlines()
            assert line.startswith(f"error: {runs} cannot be written, and aims keeps its index")
        # verify reads the log and its chain with no index
        r = CliRunner().invoke(app, ["verify", RUN.name, "--runs-dir", str(runs)])
        assert r.exit_code == 0, r.output
        assert "ok: 93 events, finished" in r.output
    finally:
        for path in paths:
            path.chmod(path.stat().st_mode | 0o200)
