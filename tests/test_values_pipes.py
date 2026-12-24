"""``-f <(command)``, ``-f /dev/stdin`` and named pipes are read once, like Helm (N3)."""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ENGINE = f"{sys.executable} -m helm_valuetrace.cli"
VT = f"{sys.executable} -m valuetrace_tui"

pytestmark = pytest.mark.skipif(os.name != "posix", reason="pipes as files need POSIX")


@pytest.fixture
def work(tmp_path):
    root = tmp_path / "c"
    (root / "templates").mkdir(parents=True)
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (root / "values.yaml").write_text("a: 0\nb: 0\nc: 0\nd: 0\n")
    (root / "templates" / "cm.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: c}\n"
        "data:\n  v: {{ toJson .Values | quote }}\n"
    )
    (tmp_path / "mid.yaml").write_text("b: 2\nc: 2\n")
    (tmp_path / "tmp").mkdir()
    return tmp_path


def environment(work):
    return {
        **os.environ,
        "TMPDIR": str(work / "tmp"),
        "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(ROOT / "tui" / "src")]),
    }


def bash(work, command, stdin=""):
    return subprocess.run(
        ["bash", "-c", command],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=work,
        env=environment(work),
        timeout=120,
    )


NAMED_WRITER = "timeout 20 bash -c \"printf 'from a named pipe' > named\" >/dev/null 2>&1"
TWO_PIPES = "-f <(echo '{a: 1, b: 1, c: 1}') -f mid.yaml -f <(echo '{c: 3, d: 3}')"


@pytest.mark.parametrize("variable", ["HELM3_BIN", "HELM4_BIN"])
@pytest.mark.parametrize(
    ("args", "stdin"),
    [(TWO_PIPES, ""), ("-f mid.yaml -f /dev/stdin", "{a: 5}\n"), ("-f /dev/fd/0", "{a: 6}\n")],
    ids=["two pipes and a file", "/dev/stdin", "/dev/fd/0"],
)
def test_values_from_pipes_match_helm(work, variable, args, stdin):
    helm = os.environ.get(variable)
    if not helm:
        pytest.skip(f"{variable} is not set")
    real = bash(work, f"{helm} template c {args}", stdin)
    assert real.returncode == 0, real.stderr
    expected = json.loads(yaml.safe_load(real.stdout)["data"]["v"])
    mine = bash(work, f"{ENGINE} c {args} -o json", stdin)
    assert mine.returncode == 0, mine.stderr
    assert {r["key"]: r["value"] for r in json.loads(mine.stdout)["values"]} == expected


@pytest.mark.parametrize("variable", ["HELM3_BIN", "HELM4_BIN"])
@pytest.mark.parametrize(
    ("args", "stdin"),
    [
        ("--set-file a=<(printf 'one\\ntwo\\n')", ""),
        ("--set-file a=<(printf one),b=<(printf two) --set-file c=<(printf three)", ""),
        ("--set-file a=-", "typed"),
        ("--set-file a=/dev/stdin", "typed"),
        ("--set-file a=/dev/null", ""),
        ("--set-file a=<(true)", ""),
        ("--set-file a=./named", ""),
        ("-f <(echo '{b: 5}') --set-file a=<(printf one) --set c=7", ""),
        ("--set-file 'x\\.y=/dev/stdin'", "typed"),
        ("-f /dev/null", ""),
    ],
)
def test_a_value_from_a_pipe_matches_helm(work, variable, args, stdin):
    helm = os.environ.get(variable)
    if not helm:
        pytest.skip(f"{variable} is not set")
    write = f"mkfifo named; {NAMED_WRITER} & " if "named" in args else ""
    real = bash(work, f"{write}{helm} template c {args}", stdin)
    assert real.returncode == 0, real.stderr
    expected = json.loads(yaml.safe_load(real.stdout)["data"]["v"])
    write = write.removeprefix("mkfifo named; ")
    mine = bash(work, f"{write}{ENGINE} c {args} -o json --no-redact", stdin)
    assert mine.returncode == 0, mine.stderr
    assert {r["path"][0]: r["value"] for r in json.loads(mine.stdout)["values"]} == expected
    assert list((work / "tmp").iterdir()) == []


@pytest.mark.parametrize(
    "command",
    [
        f"{ENGINE} c --set-file a=<(printf hello)",
        f"{ENGINE} c --set-file a=<(printf hello) explain a",
        f"{VT} c --set-file a=<(printf hello) --report --no-session",
        f"{VT} c --set-file a=<(printf hello) --where a --no-session",
        f"{ENGINE} diff --before-chart c --after-chart c --after-set-file a=<(printf hello)"
        " --verbose",
    ],
)
def test_every_program_reads_a_value_from_a_pipe(work, command):
    done = bash(work, command)
    assert "hello" in done.stdout and "--set-file[1]" in done.stdout, done.stdout + done.stderr
    assert "valuetrace-values-" not in done.stdout + done.stderr
    assert list((work / "tmp").iterdir()) == []


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ("--set-file a=-,b=-", "can be given only once"),
        ("--set-file a=/dev/stdin -f -", "can be given only once"),
        ("-f - --set-file a=-", "can be given only once"),
        ("--set-file a=/dev/zero", "/dev/zero is a device; --set-file needs a file or a pipe"),
        ("--set-file a=/dev/fd/87", "/dev/fd/87 is not open"),
        ("--set-file a=<(yes aaaaaaaaaaaaaaaaaaaa)", "larger than"),
        ("--set-file a=missing", "file not found for key 'a': missing"),
        ("--set-file nothing", "expected key=path"),
    ],
)
def test_a_value_that_cannot_be_read_says_why(work, args, message):
    for program in (f"{ENGINE} c", f"{VT} c --report --no-session"):
        done = bash(work, f"echo 'a: 1' | {program} {args}")
        assert done.returncode == 1 and message in done.stderr, done.stderr
    assert list((work / "tmp").iterdir()) == []


@pytest.mark.parametrize(
    "command",
    [
        f"{ENGINE} c {TWO_PIPES}",
        f"{ENGINE} c {TWO_PIPES} -o json",
        f"{ENGINE} c {TWO_PIPES} explain a",
        f"{VT} c {TWO_PIPES} --report --no-session",
        f"{ENGINE} diff --before-chart c --after-chart c "
        + TWO_PIPES.replace("-f", "--after-values"),
        f"{ENGINE} c --deny-source '<pipe 1>' {TWO_PIPES}",
        f"{VT} c -f mid.yaml --reference-values <(echo 'zz: 1') --report --no-session",
    ],
)
def test_the_source_has_a_clear_name(work, command):
    done = bash(work, command)
    shown = done.stdout + done.stderr
    assert "<pipe 1>" in shown, shown
    for bad in ("/proc/", "/dev/fd", "pipe:[", "valuetrace-values-"):
        assert bad not in shown, shown
    assert list((work / "tmp").iterdir()) == []


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("render-check c --samples 2 -f <(echo 'a: 1')", '"completed_samples": 2'),
        (
            "impact c --before-values <(echo 'a: 1') --after-values <(echo 'a: 2')",
            '"classification": "VERIFIED"',
        ),
        (
            "whynot c --expect-kind Secret --candidate a -f <(echo 'a: 1')",
            '"baseline_validated": true',
        ),
    ],
)
def test_rendering_commands_read_pipes(work, command, expected):
    helm = os.environ.get("HELM_BIN")
    if not helm:
        pytest.skip("HELM_BIN is not set")
    done = bash(work, f"{ENGINE} {command} -o json --helm-executable {helm}")
    assert expected in done.stdout, done.stdout + done.stderr
    assert list((work / "tmp").iterdir()) == []


@pytest.mark.parametrize(
    "command",
    [
        "whynot c --expect-kind Secret --candidate a -f <(echo 'a: 1') --export-witnesses out",
        "autopsy c --rule IMMUTABLE_SELECTOR_CHANGE --before-values <(echo 'a: 1') "
        "--after-values mid.yaml --export-reduction out",
    ],
)
def test_an_export_cannot_name_a_pipe(work, command):
    rules = bash(work, f"{ENGINE} autopsy --help").stdout
    first = re.search(r"--rule \{([^,}]+)", rules)
    assert first
    done = bash(
        work, f"{ENGINE} {command.replace('IMMUTABLE_SELECTOR_CHANGE', first[1].split()[0])}"
    )
    assert done.returncode == 1 and "needs values files that stay" in done.stderr, done.stderr
    assert "YOUR-COMMAND > saved.yaml" in done.stderr and "saved.yaml" in done.stderr
    assert not (work / "out").exists()


@pytest.mark.parametrize("args", ["-f /dev/stdin -f /dev/stdin", "-f - -f /dev/stdin"])
def test_the_same_pipe_twice_is_refused(work, args):
    done = bash(work, f"echo 'a: 1' | {ENGINE} c {args}")
    assert done.returncode == 1 and "can be given only once" in done.stderr


def test_devices_and_sockets_are_refused_by_name(work):
    with socket.socket(socket.AF_UNIX) as sock:
        here = Path.cwd()
        os.chdir(work)
        try:
            sock.bind("s.sock")
        finally:
            os.chdir(here)
        for name, kind in (("/dev/zero", "a device"), ("s.sock", "a socket")):
            for program in (f"{ENGINE} c", f"{VT} c --report --no-session"):
                done = bash(work, f"{program} -f {name}")
                assert done.returncode == 1
                assert f"{name} is {kind}" in done.stderr


def test_too_much_data_is_refused(work):
    done = bash(work, f"{ENGINE} c -f <(yes aaaaaaaaaaaaaaaaaaaa)")
    assert done.returncode == 1 and "<pipe 1>: larger than 8388608 bytes" in done.stderr
    assert list((work / "tmp").iterdir()) == []


def test_a_pipe_that_is_not_open_is_explained(work):
    done = bash(work, f"{ENGINE} c -f /dev/fd/87")
    assert done.returncode == 1 and "/dev/fd/87 is not open in this program" in done.stderr


def test_a_silent_named_pipe_says_what_it_waits_for_and_ends(work, monkeypatch, capsys):
    from helm_valuetrace import values_args
    from helm_valuetrace.exceptions import ValueTraceError

    os.mkfifo(work / "quiet")
    monkeypatch.setattr(values_args, "PIPE_NOTICE_SECONDS", 0.05)
    monkeypatch.setattr(values_args, "PIPE_TIMEOUT_SECONDS", 0.1)
    with pytest.raises(ValueTraceError, match="is a program writing to this pipe"):
        values_args.open_values_file(str(work / "quiet"))
    assert f"Waiting for data from {work / 'quiet'}" in capsys.readouterr().err


def test_a_named_pipe_with_a_late_writer_is_read(work):
    os.mkfifo(work / "late")
    done = bash(work, f"(sleep 1; echo 'a: 4' > late) & {ENGINE} c -f late -o json")
    rows = {r["key"]: (r["value"], r["source"]) for r in json.loads(done.stdout)["values"]}
    assert rows["a"] == (4, "late:1")


# The first pipe is complete, so its copy exists while the second one is still awaited.
@pytest.mark.parametrize("end", ["normal", "error", signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("module", ["helm_valuetrace.cli", "valuetrace_tui"])
def test_the_private_copy_is_deleted_however_the_run_ends(work, module, end):
    os.mkfifo(work / "hold")
    argv = [sys.executable, "-m", module, "c", "-f", "/dev/stdin", "-f", "hold"]
    if module == "valuetrace_tui":
        argv += ["--report", "--no-session"]
    process = subprocess.Popen(
        argv,
        cwd=work,
        env=environment(work),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        process.stdin.write(b"a: hunter-made-up\n")
        process.stdin.close()
        process.stdin = None
        # Our writer opens only when the program has opened the pipe to read it.
        writer = os.open(work / "hold", os.O_WRONLY)
        copies = list((work / "tmp").glob("*/*"))
        assert len(copies) == 1
        assert copies[0].stat().st_mode & 0o777 == 0o600
        assert copies[0].parent.stat().st_mode & 0o777 == 0o700
        if isinstance(end, signal.Signals):
            process.send_signal(end)
        else:
            os.write(writer, b"b: 1\n" if end == "normal" else b"b: [1\n")
            os.close(writer)
            writer = None
        _, stderr = process.communicate(timeout=60)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    if writer is not None:
        os.close(writer)
    assert (process.returncode == 0) is (end == "normal"), stderr
    assert list((work / "tmp").iterdir()) == []
