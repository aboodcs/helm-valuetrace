"""Git protocol bounds, immutable pinning, mutation detection and process cleanup."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from helm_valuetrace.git_analysis.models import GitAnalysisError, GitBudget, GitPreparationLimits
from helm_valuetrace.git_analysis.plumbing import ObjectReader, commit_tree
from helm_valuetrace.git_analysis.prepare import SnapshotPreparer
from helm_valuetrace.git_analysis.report import attach_git
from helm_valuetrace.git_analysis.repository import LocalRepository
from helm_valuetrace.git_analysis.worker import resolve_revisions
from helm_valuetrace.snapshot_analysis import (
    AnalysisLimits,
    AnalysisOutcome,
    SetterInputs,
    SnapshotConfig,
    analyze_snapshots,
)
from helm_valuetrace.snapshot_analysis.runner import _exchange
from tests.git_fixtures import LocalGitFixture

ROOT = Path(__file__).resolve().parents[2]
CANARY = "GIT_PROTOCOL_CANARY_c521798"


def open_reader(tmp_path):
    repo = LocalGitFixture(tmp_path / "source")
    repo.chart()
    commit = repo.commit()
    private = tmp_path / "private"
    private.mkdir()
    budget = GitBudget(AnalysisLimits(), GitPreparationLimits(), deadline=time.monotonic() + 10)
    repository = LocalRepository(str(repo.root), private, budget, "sha1")
    reader = ObjectReader(repository, "/usr/bin/git", budget, time.monotonic() + 10)
    return repo, commit, repository, reader


def test_object_size_is_checked_before_requesting_blob_contents(tmp_path):
    _repo, _commit, repository, reader = open_reader(tmp_path)
    try:
        preparer = SnapshotPreparer(reader, "a" * 40, tmp_path / "snapshot")
        with (
            patch.object(reader, "info", return_value=("blob", 3 * 1024**2)),
            patch.object(
                reader, "read", side_effect=AssertionError("oversized contents must not be read")
            ),
            pytest.raises(GitAnalysisError, match="GIT_BLOB_BYTES_LIMIT"),
        ):
            preparer.file(("large.yaml",), (b"100644", "b" * 40))
        assert not (tmp_path / "snapshot/large.yaml").exists()
    finally:
        reader.close()
        repository.close()


def test_branch_move_after_resolution_cannot_change_the_pinned_snapshot(tmp_path):
    repo, commit, repository, reader = open_reader(tmp_path)
    try:
        repo.git("update-ref", "refs/heads/approved", commit)
        ids, trees = resolve_revisions(
            repository,
            reader,
            [
                {"revision": "refs/heads/approved"},
                {"revision": commit},
            ],
        )
        repo.write("charts/app/values.yaml", "replicas: 99\n")
        moved = repo.commit()
        repo.git("update-ref", "refs/heads/approved", moved)
        # Do not verify the now deliberately mutated store: test object pinning.
        snapshot = SnapshotPreparer(reader, trees[0], tmp_path / "snapshot").prepare(
            {
                "chart": "charts/app",
                "values": [],
                "reference_values": None,
                "setters": {
                    name: []
                    for name in ("set", "set_string", "set_file", "set_json", "set_literal")
                },
                "helm_major_version": 3,
            },
            False,
        )
        assert ids == [commit, commit]
        assert "replicas: 1" in (snapshot.root / "charts/app/values.yaml").read_text()
    finally:
        reader.close()
        repository.close()


def test_object_storage_mutation_is_detected(tmp_path):
    repo, commit, repository, reader = open_reader(tmp_path)
    try:
        commit_tree(reader, commit)
        repo.object("blob", b"new object")
        with pytest.raises(GitAnalysisError, match="GIT_REPOSITORY_MUTATED"):
            repository.verify()
    finally:
        reader.close()
        repository.close()


def test_cat_file_timeout_terminates_and_reaps_the_process(tmp_path, monkeypatch):
    repo = LocalGitFixture(tmp_path / "source")
    repo.chart()
    commit = repo.commit()
    private = tmp_path / "private"
    private.mkdir()
    budget = GitBudget(AnalysisLimits(), GitPreparationLimits())
    repository = LocalRepository(str(repo.root), private, budget, "sha1")
    original = subprocess.Popen

    def hung_process(_command, **kwargs):
        return original([sys.executable, "-I", "-c", "import time; time.sleep(10)"], **kwargs)

    monkeypatch.setattr("helm_valuetrace.git_analysis.plumbing.subprocess.Popen", hung_process)
    reader = ObjectReader(repository, "/usr/bin/git", budget, time.monotonic() + 0.1)
    try:
        with pytest.raises(GitAnalysisError, match="GIT_PREPARATION_TIME_LIMIT"):
            reader.info(commit)
    finally:
        reader.close()
        repository.close()
    assert reader.process.poll() is not None


@pytest.mark.parametrize(
    "output",
    [
        CANARY * 1000,
        "0" * 40 + " blob 9999999999999999999999999999999\n",
        "incorrect header\n",
    ],
)
def test_malicious_git_protocol_output_is_bounded_and_not_echoed(tmp_path, monkeypatch, output):
    repo = LocalGitFixture(tmp_path / "source")
    repo.chart()
    commit = repo.commit()
    private = tmp_path / "private"
    private.mkdir()
    budget = GitBudget(AnalysisLimits(), GitPreparationLimits())
    repository = LocalRepository(str(repo.root), private, budget, "sha1")
    original = subprocess.Popen
    script = (
        "import sys,time; sys.stdin.readline(); sys.stdout.write("
        + repr(output)
        + "); sys.stdout.flush(); time.sleep(10)"
    )

    def fake_git(_command, **kwargs):
        return original([sys.executable, "-I", "-c", script], **kwargs)

    monkeypatch.setattr("helm_valuetrace.git_analysis.plumbing.subprocess.Popen", fake_git)
    reader = ObjectReader(repository, "/usr/bin/git", budget, time.monotonic() + 1)
    try:
        with pytest.raises(GitAnalysisError) as error:
            reader.info(commit)
        assert CANARY not in str(error.value)
    finally:
        reader.close()
        repository.close()


def test_real_git_inherits_the_kernel_address_space_limit(tmp_path):
    repo = LocalGitFixture(tmp_path / "source")
    repo.chart()
    commit = repo.commit()
    private = tmp_path / "private"
    private.mkdir()
    script = """
import sys, resource
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from helm_valuetrace.snapshot_analysis import AnalysisLimits
from helm_valuetrace.snapshot_analysis.worker import enforcement
from helm_valuetrace.git_analysis.models import GitBudget, GitPreparationLimits
from helm_valuetrace.git_analysis.repository import LocalRepository
from helm_valuetrace.git_analysis.plumbing import ObjectReader
import time
limits = AnalysisLimits(memory_bytes=64*1024**2)
assert enforcement(limits)['memory']
budget = GitBudget(limits, GitPreparationLimits())
repository = LocalRepository(sys.argv[2], Path(sys.argv[3]), budget, 'sha1')
reader = ObjectReader(repository, '/usr/bin/git', budget, time.monotonic()+5)
try:
    assert reader.info(sys.argv[4])[0] == 'commit'
    process = Path('/proc') / str(reader.process.pid)
    assert process.joinpath('exe').readlink().name == 'git'
    line = next(row for row in process.joinpath('limits').read_text().splitlines()
                if row.startswith('Max address space'))
    assert line.split()[3:5] == [str(64*1024**2)]*2
    print('Git address space bounded')
finally:
    reader.close()
    repository.close()
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            script,
            str(ROOT / "src"),
            str(repo.root),
            str(private),
            commit,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "Git address space bounded"


def test_outer_deadline_kills_joined_descendants_and_cleans_scratch(tmp_path, monkeypatch):
    original = subprocess.Popen
    pid_file = tmp_path / "descendant.pid"
    scratch_roots = []
    script = """
import pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'])
pathlib.Path(sys.argv[1]).write_text(str(child.pid))
time.sleep(10)
"""

    def joined_process(_command, **kwargs):
        return original([sys.executable, "-I", "-c", script, str(pid_file)], **kwargs)

    import tempfile

    directory = tempfile.TemporaryDirectory

    def owned_directory(**kwargs):
        value = directory(dir=tmp_path, **kwargs)
        scratch_roots.append(Path(value.name))
        return value

    monkeypatch.setattr("helm_valuetrace.snapshot_analysis.runner.subprocess.Popen", joined_process)
    monkeypatch.setattr(
        "helm_valuetrace.snapshot_analysis.runner.tempfile.TemporaryDirectory", owned_directory
    )
    document, reason = _exchange(b"{}", AnalysisLimits(), time.monotonic() + 0.3)
    assert document is None and reason == "EXECUTION_TIME_LIMIT"
    assert scratch_roots and all(not path.exists() for path in scratch_roots)
    pid = int(pid_file.read_text())
    # A killed orphan can briefly remain a zombie awaiting the OS init reaper;
    # it must not be running. The direct worker itself is always wait() reaped.
    proc = Path("/proc") / str(pid)

    def state():
        try:
            return (proc / "stat").read_text().split()[2]
        except (FileNotFoundError, ProcessLookupError):
            return None

    if state() not in (None, "Z"):
        # On a loaded host the kernel may not yet have scheduled the exit of a
        # process that already received SIGKILL, so it can still show "R".
        # Require SIGKILL to be pending, then require the exit within a bound.
        try:
            fields = dict(line.split(":", 1) for line in (proc / "status").read_text().splitlines())
            pending = int(fields["SigPnd"], 16) | int(fields["ShdPnd"], 16)
            assert pending & (1 << (signal.SIGKILL - 1)), "descendant was not sent SIGKILL"
        except (FileNotFoundError, ProcessLookupError):
            pass
        give_up = time.monotonic() + 5
        while state() not in (None, "Z") and time.monotonic() < give_up:
            time.sleep(0.01)
    assert state() in (None, "Z"), "descendant survived the outer deadline"


def test_git_metadata_truncation_keeps_full_summary_with_minimum_report_budget(tmp_path):
    root = tmp_path / "snapshot"
    chart = root / "chart"
    chart.mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: app\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("replicas: 1\n")
    left = SnapshotConfig(root, "chart")
    right = SnapshotConfig(root, "chart", setters=SetterInputs(set=("replicas=3",)))
    direct = analyze_snapshots(left, right)
    metadata = {"base_commit": "a" * 40, "head_commit": "b" * 40}
    result = attach_git(direct.report, metadata, 2048)
    assert result.outcome is AnalysisOutcome.CHANGED and result.report.comparison_complete
    assert result.report.summary.changed_paths == 1
    assert len(result.report.to_json()) <= 2048
    assert result.report.to_dict()["metadata"]["git"] == metadata


def test_git_execution_is_disabled_when_kernel_memory_enforcement_is_unavailable(tmp_path, capsys):
    from helm_valuetrace.git_analysis.worker import main

    control = {
        "analysis": vars(AnalysisLimits()),
        "git": vars(GitPreparationLimits()),
        "binary": "/usr/bin/git",
    }
    with (
        patch("helm_valuetrace.git_analysis.worker.enforcement", return_value={"memory": False}),
        patch(
            "helm_valuetrace.git_analysis.worker.process",
            side_effect=AssertionError("must not start Git"),
        ),
    ):
        main(control, str(tmp_path))
    document = json.loads(capsys.readouterr().out)
    assert document["status"] == "internal_error" and not document["comparison_complete"]
    assert document["diagnostics"][0]["code"] == "GIT_MEMORY_ENFORCEMENT_UNAVAILABLE"
