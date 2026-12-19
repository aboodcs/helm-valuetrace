"""Real disposable repositories: committed content, isolated Git, bounded safe reports."""

from __future__ import annotations

import os
import shutil
import tarfile
import zlib
from dataclasses import asdict, replace

import pytest
import yaml

from helm_valuetrace.git_analysis import (
    GitComparisonConfig,
    GitPreparationLimits,
    GitSnapshotConfig,
    compare_git_revisions,
)
from helm_valuetrace.snapshot_analysis import (
    AnalysisLimits,
    AnalysisOutcome,
    AnalysisPolicy,
    SetterInputs,
)
from tests.git_fixtures import LocalGitFixture

CANARY = "GIT_CANARY_78da284fa9"


@pytest.fixture
def repository(tmp_path):
    repo = LocalGitFixture(tmp_path / "repository")
    repo.chart()
    base = repo.commit()
    return repo, base


def compare(repo, base, head=None, *, left=None, right=None, **options):
    return compare_git_revisions(
        GitComparisonConfig(
            repo.root,
            left or GitSnapshotConfig(base, "charts/app"),
            right or GitSnapshotConfig(head or base, "charts/app"),
            repo.object_format,
        ),
        **options,
    )


def failed(result, outcome=AnalysisOutcome.INVALID_INPUT):
    assert result.outcome is outcome
    assert not result.successful and not result.report.comparison_complete
    assert result.report.summary is None and result.report.changes == ()
    assert CANARY not in repr(result) + repr(asdict(result)) + result.report.to_json()
    return result.report.to_dict()["diagnostics"][0]["code"]


@pytest.mark.parametrize("major", [3, 4])
def test_identical_commits_preserve_logical_sources_and_deterministic_reports(repository, major):
    repo, base = repository
    first = compare(repo, base, helm_major_version=major)
    second = compare(repo, base, helm_major_version=major)
    assert first.outcome is AnalysisOutcome.CLEAN
    assert first.report.to_json() == second.report.to_json()
    assert first.report.summary.changed_paths == 0
    metadata = first.report.to_dict()["metadata"]
    assert metadata["git"]["base_commit"] == metadata["git"]["head_commit"] == base
    assert metadata["helm_semantics"] == {"base": major, "head": major}
    assert str(repo.root) not in first.report.to_json()


def test_changed_committed_values_ignore_dirty_working_tree(repository):
    repo, base = repository
    repo.write("charts/app/values.yaml", "replicas: 3\npassword: " + CANARY + "\n")
    head = repo.commit(CANARY)
    repo.write("charts/app/values.yaml", "replicas: 999\npassword: PRIVATE_DIRTY\n")
    repo.write("untracked.yaml", "private: data")
    before = repo.fingerprint()
    result = compare(repo, base, head)
    assert result.outcome is AnalysisOutcome.CHANGED
    entries = {entry.key: entry for entry in result.report.changes}
    assert entries["replicas"].before.value == 1 and entries["replicas"].after.value == 3
    assert entries["replicas"].after.winning_source.source == "charts/app/values.yaml"
    assert entries["password"].after.value == "<redacted>"
    assert CANARY not in result.report.to_json()
    assert repo.fingerprint() == before


def test_source_only_changes_and_multiple_independent_ordered_files(repository):
    repo, _base = repository
    repo.write("env/common.yaml", "replicas: 2\n")
    repo.write("env/prod.yaml", "replicas: 3\n")
    base = repo.commit()
    source = compare(
        repo,
        base,
        right=GitSnapshotConfig(base, "charts/app", setters=SetterInputs(set=("replicas=1",))),
    )
    assert source.report.to_dict()["changes"][0]["changes"] == [
        "WINNING_SOURCE_CHANGED",
        "CONTRIBUTING_SOURCES_CHANGED",
    ]
    ordered = compare(
        repo,
        base,
        left=GitSnapshotConfig(base, "charts/app", ("env/common.yaml", "env/prod.yaml")),
        right=GitSnapshotConfig(base, "charts/app", ("env/prod.yaml", "env/common.yaml")),
    )
    entry = ordered.report.changes[0]
    assert entry.before.value == 3 and entry.after.value == 2
    assert entry.before.winning_source.source == "snapshot/env/prod.yaml"
    assert entry.after.winning_source.source == "snapshot/env/common.yaml"


def test_different_chart_paths_are_real_source_changes(repository):
    repo, _base = repository
    repo.chart("charts/other")
    base = repo.commit()
    result = compare(repo, base, right=GitSnapshotConfig(base, "charts/other"))
    assert result.has_changes
    assert all(
        "MODIFIED" not in [category.value for category in entry.changes]
        for entry in result.report.changes
    )
    assert result.report.changes[0].before.winning_source.source == "charts/app/values.yaml"
    assert result.report.changes[0].after.winning_source.source == "charts/other/values.yaml"


def test_all_setters_precedence_escaped_paths_and_relative_set_file(repository):
    repo, _base = repository
    repo.write("payload,part.txt", "file-content")
    base = repo.commit()
    setters = SetterInputs(
        set=(r"value=set,a\.b=2,a.b=3,ports[0]=8080",),
        set_string=("value=string,number=003",),
        set_json=('value="json",object={"enabled":true}',),
        set_file=(r"value=payload\,part.txt,file=payload\,part.txt",),
        set_literal=("value=literal,commas",),
    )
    result = compare(repo, base, right=GitSnapshotConfig(base, "charts/app", setters=setters))
    entries = {entry.key: entry for entry in result.report.changes}
    assert entries["value"].after.value == "literal,commas"
    assert entries["file"].after.value == "file-content"
    assert entries["number"].after.value == "003"
    assert entries["ports"].after.value == [8080]
    assert entries[r"a\.b"].after.value == 2 and entries["a.b"].after.value == 3
    filtered = compare(
        repo, base, right=GitSnapshotConfig(base, "charts/app", setters=setters), paths=(r"a\.b",)
    )
    assert len(filtered.report.changes) == 1 and filtered.report.changes[0].path == ("a.b",)


@pytest.mark.parametrize("packed", [False, True])
def test_local_branch_refs_resolve_to_full_immutable_commits(repository, packed):
    repo, base = repository
    repo.git("update-ref", "refs/heads/approved", base)
    if packed:
        repo.git("pack-refs", "--all", "--prune")
    result = compare(repo, base, left=GitSnapshotConfig("refs/heads/approved", "charts/app"))
    assert result.outcome is AnalysisOutcome.CLEAN
    assert result.report.to_dict()["metadata"]["git"]["base_commit"] == base


@pytest.mark.parametrize(
    "selector",
    [
        "HEAD",
        "main",
        "HEAD~1",
        "HEAD^",
        "HEAD:path",
        "HEAD@{1}",
        "--help",
        "-c",
        "--upload-pack=" + CANARY,
        ":/message",
        "a" * 12,
        "refs/remotes/origin/main",
        "refs/tags/v1",
        "refs/heads/../../HEAD",
        "refs/heads/name.lock",
        "refs/heads/a\n" + CANARY,
        "refs/heads/a//b",
        "refs/heads/@{1}",
    ],
)
def test_unapproved_revision_expressions_and_option_injection_are_rejected(repository, selector):
    repo, base = repository
    assert (
        failed(compare(repo, base, left=GitSnapshotConfig(selector, "charts/app")))
        == "INVALID_GIT_REVISION_SELECTOR"
    )


@pytest.mark.parametrize("selector", ["0" * 40, "refs/heads/missing"])
def test_missing_revisions_are_not_fetched(repository, selector):
    repo, base = repository
    assert (
        failed(compare(repo, base, left=GitSnapshotConfig(selector, "charts/app")))
        == "MISSING_GIT_REVISION"
    )


def test_blob_and_tag_ids_cannot_masquerade_as_commits(repository):
    repo, base = repository
    blob = repo.object("blob", b"replicas: 2\n")
    tag = repo.object("tag", f"object {base}\ntype commit\ntag fixture\n\nfixture\n".encode())
    for oid in (blob, tag):
        assert (
            failed(compare(repo, base, left=GitSnapshotConfig(oid, "charts/app")))
            == "GIT_REVISION_NOT_COMMIT"
        )


@pytest.mark.parametrize("kind", ["missing", "corrupt"])
def test_missing_or_hash_mismatched_selected_blobs_fail_explicitly(repository, kind):
    repo, base = repository
    oid = repo.git("rev-parse", base + ":charts/app/values.yaml")
    path = repo.git_dir / "objects" / oid[:2] / oid[2:]
    if kind == "missing":
        path.unlink()
    else:
        path.chmod(0o600)
        path.write_bytes(zlib.compress(b"blob 1\0Z"))
    expected = "MISSING_GIT_OBJECT" if kind == "missing" else "GIT_OBJECT_HASH_MISMATCH"
    assert failed(compare(repo, base)) == expected


@pytest.mark.parametrize("mode", [b"120000", b"160000"])
def test_selected_symlinks_and_gitlinks_are_never_followed(repository, mode):
    repo, base = repository
    oid = repo.object("blob", ("/outside/" + CANARY).encode()) if mode == b"120000" else base
    root = repo.tree([(mode, b"charts", oid)])
    commit = repo.raw_commit(root)
    assert failed(compare(repo, base, commit)) == "UNSUPPORTED_GIT_ENTRY"


@pytest.mark.parametrize(
    "name",
    [
        b"..",
        b".",
        b"../outside",
        b"/absolute",
        b"a/b",
        b"a\\b",
        b"newline\nname",
        b"tab\tname",
        b"\xff",
        b".git",
    ],
)
def test_malformed_tree_paths_are_rejected(repository, name):
    repo, base = repository
    blob = repo.object("blob", b"data")
    tree = repo.tree([(b"100644", name, blob)])
    commit = repo.raw_commit(tree)
    failed(compare(repo, base, commit))


def test_duplicate_tree_paths_and_wrong_tree_object_types(repository):
    repo, base = repository
    blob = repo.object("blob", b"data")
    duplicate = repo.raw_commit(repo.tree([(b"100644", b"same", blob), (b"100644", b"same", blob)]))
    assert failed(compare(repo, base, duplicate)) == "INVALID_GIT_TREE_PATH"
    wrong = repo.raw_commit(blob)
    assert failed(compare(repo, base, wrong)) == "INVALID_GIT_OBJECT_TYPE"


@pytest.mark.parametrize(
    "path", ["../outside", "/etc/passwd", r"C:\outside", "charts/../../outside", "bad\0path"]
)
def test_configuration_path_traversal_is_invalid(repository, path):
    repo, base = repository
    failed(compare(repo, base, right=GitSnapshotConfig(base, path)))


def test_missing_chart_and_values_paths_are_invalid(repository):
    repo, base = repository
    assert (
        failed(compare(repo, base, right=GitSnapshotConfig(base, "missing"))) == "MISSING_GIT_CHART"
    )
    assert (
        failed(compare(repo, base, right=GitSnapshotConfig(base, "charts/app", ("missing.yaml",))))
        == "MISSING_GIT_PATH"
    )


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("max_objects", 1, "GIT_OBJECTS_LIMIT"),
        ("max_tree_entries", 1, "GIT_TREE_ENTRIES_LIMIT"),
        ("max_tree_bytes", 10, "GIT_TREE_BYTES_LIMIT"),
        ("max_commit_bytes", 10, "GIT_COMMIT_BYTES_LIMIT"),
        ("max_object_store_entries", 1, "GIT_OBJECT_STORE_ENTRIES_LIMIT"),
        ("max_object_store_bytes", 1, "GIT_OBJECT_STORE_BYTES_LIMIT"),
        ("max_temporary_bytes", 1024, "GIT_TEMPORARY_BYTES_LIMIT"),
        ("preparation_seconds", 0.001, "GIT_PREPARATION_TIME_LIMIT"),
    ],
)
def test_git_preparation_hard_limits_never_return_success(repository, field, value, code):
    repo, base = repository
    result = compare(repo, base, git_limits=replace(GitPreparationLimits(), **{field: value}))
    assert failed(result, AnalysisOutcome.RESOURCE_LIMIT) == code


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("max_input_files", 3, "GIT_SELECTED_FILES_LIMIT"),
        ("max_file_bytes", 10, "GIT_BLOB_BYTES_LIMIT"),
        ("max_total_input_bytes", 100, "GIT_EXTRACTED_BYTES_LIMIT"),
        ("max_nesting_depth", 1, "GIT_TRAVERSAL_DEPTH_LIMIT"),
        ("execution_seconds", 0.001, "EXECUTION_TIME_LIMIT"),
    ],
)
def test_analysis_budgets_also_bound_git_preparation(repository, field, value, code):
    repo, base = repository
    result = compare(repo, base, limits=replace(AnalysisLimits(), **{field: value}))
    assert failed(result, AnalysisOutcome.RESOURCE_LIMIT) == code


def test_large_unselected_files_are_not_exported_but_tree_enumeration_is_bounded(repository):
    repo, _base = repository
    for i in range(1000):
        repo.write(f"unrelated{i:04}.txt", "data")
    repo.write("charts/app/templates/danger.sh", "#!/bin/sh\nexit 99\n")
    repo.write("unrelated/large.bin", b"x" * (3 * 1024**2))
    base = repo.commit()
    result = compare(repo, base)
    assert result.outcome is AnalysisOutcome.CLEAN
    assert result.report.to_dict()["metadata"]["git"]["selected_files"] == 4
    failed(
        compare(repo, base, git_limits=replace(GitPreparationLimits(), max_tree_entries=100)),
        AnalysisOutcome.RESOURCE_LIMIT,
    )


def test_different_commit_ids_with_identical_trees_do_not_change_sources(repository):
    repo, base = repository
    head = repo.commit("metadata-only")
    assert head != base
    result = compare(repo, base, head)
    assert result.outcome is AnalysisOutcome.CLEAN and result.report.summary.changed_paths == 0


def test_dependency_selection_ignores_unrelated_regular_files_like_the_resolver(repository):
    repo, _base = repository
    repo.write("charts/app/charts/README.txt", "unused")
    repo.write("charts/app/charts/examples/README.txt", "unused directory")
    base = repo.commit()
    result = compare(repo, base, experimental_subcharts=True)
    assert result.outcome is AnalysisOutcome.CLEAN
    assert result.report.to_dict()["metadata"]["git"]["selected_files"] == 4


def test_excessive_selected_directory_depth_is_bounded(repository):
    repo, _base = repository
    chart = "/".join(["deep"] * 33)
    repo.chart(chart)
    base = repo.commit()
    assert (
        failed(
            compare(repo, base, right=GitSnapshotConfig(base, chart)),
            AnalysisOutcome.RESOURCE_LIMIT,
        )
        == "GIT_TRAVERSAL_DEPTH_LIMIT"
    )


@pytest.mark.parametrize("storage", ["alternate", "promisor", "symlink", "hardlink", "gitfile"])
def test_unsupported_storage_cannot_redirect_git_reads(repository, tmp_path, storage):
    repo, base = repository
    if storage == "alternate":
        (repo.git_dir / "objects/info/alternates").write_text(str(tmp_path / CANARY))
    elif storage == "promisor":
        (repo.git_dir / ("objects/pack/pack-" + "a" * 40 + ".promisor")).write_text("")
    elif storage == "gitfile":
        shutil.rmtree(repo.git_dir)
        repo.write(".git", "gitdir: " + str(tmp_path / CANARY))
    else:
        oid = repo.git("rev-parse", base + ":charts/app/values.yaml")
        path = repo.git_dir / "objects" / oid[:2] / oid[2:]
        outside = tmp_path / CANARY
        outside.write_bytes(path.read_bytes())
        path.unlink()
        if storage == "symlink":
            path.symlink_to(outside)
        else:
            os.link(outside, path)
    failed(compare(repo, base))


def test_original_config_attributes_hooks_replacements_and_environment_are_ignored(
    repository, tmp_path, monkeypatch
):
    repo, base = repository
    repo.write("charts/app/values.yaml", "replicas: 3\n")
    replacement = repo.commit()
    repo.git("replace", base, replacement)
    marker = tmp_path / "EXECUTED"
    script = f"touch {marker}"
    repo.write(
        ".gitattributes", "charts/app/values.yaml filter=unsafe export-ignore export-subst\n"
    )
    attributes = repo.commit()
    with (repo.git_dir / "config").open("a") as config:
        config.write(
            f'\n[filter "unsafe"]\nsmudge = {script}\nclean = {script}\nrequired = true\n'
            f"[core]\nfsmonitor = {script}\nhooksPath = {tmp_path}\n"
            f"[include]\npath = {tmp_path / CANARY}\n"
            '[remote "origin"]\nurl = ext::unsafe\npromisor = true\n'
        )
    repo.write(".git/info/grafts", base + " " + replacement + "\n")
    (tmp_path / "post-checkout").write_text("#!/bin/sh\n" + script + "\n")
    (tmp_path / "post-checkout").chmod(0o700)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.fsmonitor")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", script)
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(tmp_path / CANARY))
    monkeypatch.setenv("GIT_SSH_COMMAND", script)
    result = compare(repo, base, attributes)
    assert result.successful
    entry = next(entry for entry in result.report.changes if entry.key == "replicas")
    assert entry.before.value == 1 and entry.after.value == 3
    assert not marker.exists()


def test_lfs_pointer_is_raw_committed_data_without_fetching(repository):
    repo, _base = repository
    pointer = (
        "version https://git-lfs.github.com/spec/v1\noid sha256:" + "a" * 64 + "\nsize 1000000\n"
    )
    repo.write("pointer.txt", pointer)
    base = repo.commit()
    result = compare(
        repo,
        base,
        right=GitSnapshotConfig(
            base, "charts/app", setters=SetterInputs(set_file=("payload=pointer.txt",))
        ),
    )
    assert result.successful
    assert (
        next(entry for entry in result.report.changes if entry.key == "payload").after.value
        == pointer
    )


def test_secret_history_metadata_private_roots_and_nested_arrays_remain_redacted(repository):
    repo, _base = repository
    repo.write(
        "charts/app/values.yaml",
        yaml.safe_dump(
            {
                "password": CANARY,
                "items": [{"token": CANARY}],
                "numeric_password": 824739102811,
                "location": str(repo.root),
            }
        ),
    )
    repo.write(CANARY + ".yaml", "password: overwritten\nreplicas: 2\n")
    base = repo.commit(CANARY)
    result = compare(
        repo,
        base,
        right=GitSnapshotConfig(
            base,
            "charts/app",
            (CANARY + ".yaml",),
            setters=SetterInputs(set=("items[0].token=changed",)),
        ),
        paths=("replicas", "password", "items"),
    )
    exposed = (
        repr(result)
        + repr(asdict(result))
        + result.report.to_json()
        + yaml.safe_dump(result.report.to_dict())
    )
    assert result.successful and CANARY not in exposed and "824739102811" not in exposed
    assert (
        str(repo.root) not in exposed
        and "TraceResult" not in exposed
        and "Assignment(" not in exposed
    )


@pytest.mark.parametrize("max_changes", [0, 1])
def test_truncation_and_violations_preserve_truthful_full_summary(repository, max_changes):
    repo, base = repository
    result = compare(
        repo,
        base,
        right=GitSnapshotConfig(
            base, "charts/app", setters=SetterInputs(set=("replicas=3,new=2",))
        ),
        policy=AnalysisPolicy(strict_unknown=True),
        limits=replace(AnalysisLimits(), max_reported_changes=max_changes, max_report_bytes=2048),
    )
    assert result.outcome is AnalysisOutcome.VIOLATIONS and result.report.comparison_complete
    assert result.report.summary.changed_paths == 2 and result.report.truncated
    assert len(result.report.to_json()) <= 2048


@pytest.mark.parametrize("format", ["sha1", "sha256"])
def test_packed_and_bare_repositories_work_without_original_git_configuration(tmp_path, format):
    repo = LocalGitFixture(tmp_path / "source", object_format=format)
    repo.chart()
    base = repo.commit()
    repo.git("repack", "-ad")
    assert compare(repo, base).outcome is AnalysisOutcome.CLEAN
    bare = tmp_path / "bare.git"
    shutil.copytree(repo.git_dir, bare)
    result = compare_git_revisions(
        GitComparisonConfig(
            bare,
            GitSnapshotConfig(base, "charts/app"),
            GitSnapshotConfig(base, "charts/app"),
            format,
        )
    )
    assert result.outcome is AnalysisOutcome.CLEAN


@pytest.mark.parametrize("major", [3, 4])
def test_chart_archives_and_supported_dependencies_preserve_existing_semantics(repository, major):
    repo, _base = repository
    repo.write(
        "charts/app/Chart.yaml",
        "apiVersion: v2\nname: app\nversion: 1.0.0\ndependencies:\n"
        "  - name: worker\n    version: 1.0.0\n    repository: file://charts/worker\n",
    )
    repo.write(
        "charts/app/charts/worker/Chart.yaml", "apiVersion: v2\nname: worker\nversion: 1.0.0\n"
    )
    repo.write("charts/app/charts/worker/values.yaml", "replicas: 2\n")
    with tarfile.open(repo.root / "app.tgz", "w:gz") as archive:
        archive.add(repo.root / "charts/app", arcname="app")
    base = repo.commit()
    identical = compare(repo, base, experimental_subcharts=True, helm_major_version=major)
    assert identical.outcome is AnalysisOutcome.CLEAN
    assert identical.report.to_dict()["validation"]["base"]["subcharts"] == 1
    archive = compare(
        repo, base, right=GitSnapshotConfig(base, "app.tgz"), helm_major_version=major
    )
    assert archive.successful and all(
        entry.before.value == entry.after.value for entry in archive.report.changes
    )


def test_malformed_chart_archive_and_json_values_fail_safely(repository):
    repo, _base = repository
    repo.write("invalid.tgz", CANARY)
    repo.write("invalid.json", '["' + CANARY + '"]')
    base = repo.commit()
    failed(
        compare(repo, base, right=GitSnapshotConfig(base, "invalid.tgz")),
        AnalysisOutcome.CHART_ERROR,
    )
    failed(compare(repo, base, right=GitSnapshotConfig(base, "charts/app", ("invalid.json",))))


def test_unicode_paths_and_keys_remain_distinct(repository):
    repo, _base = repository
    repo.write("env/日本語.yaml", "literal.key: 1\nliteral:\n  key: 2\n")
    base = repo.commit()
    result = compare(repo, base, right=GitSnapshotConfig(base, "charts/app", ("env/日本語.yaml",)))
    assert {entry.path for entry in result.report.changes} >= {("literal.key",), ("literal", "key")}


@pytest.mark.parametrize("payload", ["leading", "symbolic", "options", "multiple"])
def test_noncanonical_loose_refs_are_invalid(repository, payload):
    repo, base = repository
    values = {
        "leading": "\n" + base,
        "symbolic": "ref: refs/heads/loop\n",
        "options": "--help\n",
        "multiple": base + "\n" + base + "\n",
    }
    repo.write(".git/refs/heads/approved", values[payload])
    failed(compare(repo, base, left=GitSnapshotConfig("refs/heads/approved", "charts/app")))


def test_selected_oversized_blob_is_rejected_before_analysis(repository):
    repo, _base = repository
    repo.write("charts/app/values.yaml", "padding: " + "x" * (3 * 1024**2))
    base = repo.commit()
    assert failed(compare(repo, base), AnalysisOutcome.RESOURCE_LIMIT) == "GIT_BLOB_BYTES_LIMIT"


@pytest.mark.parametrize("kind", ["commit", "tree"])
def test_malformed_object_bodies_are_invalid(repository, kind):
    repo, base = repository
    if kind == "commit":
        commit = repo.object("commit", ("malformed " + CANARY).encode())
    else:
        commit = repo.raw_commit(repo.object("tree", b"100644 truncated"))
    failed(compare(repo, base, commit))


def test_repository_root_symlink_is_not_followed(repository, tmp_path):
    repo, base = repository
    alias = tmp_path / "alias"
    alias.symlink_to(repo.root, target_is_directory=True)
    failed(
        compare_git_revisions(
            GitComparisonConfig(
                alias, GitSnapshotConfig(base, "charts/app"), GitSnapshotConfig(base, "charts/app")
            )
        )
    )


def test_reference_file_budget_is_applied(repository):
    repo, base = repository
    repo.git("update-ref", "refs/heads/approved", base)
    result = compare(
        repo,
        base,
        left=GitSnapshotConfig("refs/heads/approved", "charts/app"),
        git_limits=replace(GitPreparationLimits(), max_reference_bytes=10),
    )
    assert failed(result, AnalysisOutcome.RESOURCE_LIMIT) == "GIT_REFERENCE_BYTES_LIMIT"


@pytest.mark.parametrize("field", ["helm_major_version", "limits", "git_limits", "policy", "paths"])
def test_invalid_control_options_fail_safely(repository, field):
    repo, base = repository
    values = {
        "helm_major_version": True,
        "limits": replace(AnalysisLimits(), max_report_bytes=1),
        "git_limits": replace(GitPreparationLimits(), preparation_seconds=float("nan")),
        "policy": AnalysisPolicy(deny_sources=(1,)),
        "paths": CANARY,
    }
    failed(compare(repo, base, **{field: values[field]}))


def test_root_chart_does_not_export_the_repository(repository):
    repo, _base = repository
    repo.chart(".")
    for number in range(200):
        repo.write(f"unrelated/directory{number}/payload.txt", "never-selected")
    base = repo.commit()
    result = compare(
        repo, base, left=GitSnapshotConfig(base, "."), right=GitSnapshotConfig(base, ".")
    )
    assert result.outcome is AnalysisOutcome.CLEAN
    assert result.report.to_dict()["metadata"]["git"]["selected_files"] == 4
