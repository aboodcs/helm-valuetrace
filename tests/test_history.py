"""``history``: which commit changed a final value, and why.

Every test builds a small Git repository in a temporary folder. ``test_same_answer_as_...``
checks the search against a slow and independent method: the main command, run on a full
checkout of every commit.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from helm_valuetrace.cli import main

CHART = "apiVersion: v2\nname: shop\nversion: 1.0.0\n"


class Repo:
    """A Git repository whose commits have fixed authors and dates."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.day = 0
        root.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *words: str, author: str = "Sam", check: bool = True) -> str:
        date = f"2026-01-{self.day // 24 + 1:02d}T{self.day % 24:02d}:00:00+00:00"
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": author,
            "GIT_AUTHOR_EMAIL": "a@example.test",
            "GIT_COMMITTER_NAME": author,
            "GIT_COMMITTER_EMAIL": "a@example.test",
            "GIT_AUTHOR_DATE": date,
            "GIT_COMMITTER_DATE": date,
        }
        done = subprocess.run(
            ["git", "-C", str(self.root), "-c", "commit.gpgSign=false", *words],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert not check or done.returncode == 0, done.stderr
        return done.stdout.strip()

    def write(self, files: dict[str, str | None]) -> None:
        for name, text in files.items():
            path = self.root / name
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def commit(self, subject: str, files: dict[str, str | None] | None = None, author="Sam"):
        self.day += 1
        self.write(files or {})
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", subject, author=author)
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.delenv("HELM_BIN", raising=False)
    found = Repo(tmp_path / "repo")
    monkeypatch.chdir(found.root)
    return found


def ask(capsys, *words: str, code: int = 0) -> dict:
    """The JSON answer. The rules of Helm 4, so no Helm program is needed."""
    capsys.readouterr()
    assert main(["history", *words, "--helm-major-version", "4", "-o", "json"]) == code
    out, err = capsys.readouterr()
    return json.loads(out) if code == 0 else {"error": err}


def steps(answer: dict) -> list[tuple]:
    """(subject, before, after) of every change of a single value, oldest first."""
    return [
        (change["subject"], value["before"]["value"], value["after"]["value"])
        for change in answer["changes"]
        for value in change["values"]
    ]


def reasons(answer: dict) -> list[str]:
    return [value["reason"] for change in answer["changes"] for value in change["values"]]


# --------------------------------------------------------------------------- the point of it
def clean_up(repo: Repo) -> None:
    repo.commit(
        "Add",
        {"Chart.yaml": CHART, "values.yaml": "replicas: 1\n", "prod.yaml": "replicas: 5\nx: 1\n"},
        "Sara",
    )
    repo.commit("Comment only", {"values.yaml": "# defaults\nreplicas: 1\n"}, "Lina")
    repo.commit("Raise the default", {"values.yaml": "# defaults\nreplicas: 2\n"}, "Lina")
    repo.commit("Clean up", {"prod.yaml": "x: 1\n"}, "Omar")
    repo.commit("Unrelated", {"README.md": "hello\n"}, "Omar")


def test_a_deleted_line_is_blamed_on_the_commit_that_deleted_it(repo, capsys):
    clean_up(repo)
    answer = ask(capsys, "replicas", "-f", "prod.yaml")
    assert steps(answer) == [("Add", None, 5), ("Clean up", 5, 2)]
    assert [c["author"] for c in answer["changes"]] == ["Sara", "Omar"]
    assert answer["changes"][0]["first_version"] and not answer["changes"][1]["first_version"]
    assert reasons(answer)[1] == (
        "prod.yaml no longer sets it, so the chart's default is used (values.yaml:2)"
    )
    # git blame names another person for the line that is used now.
    assert "Lina" in repo.git("blame", "-L2,2", "values.yaml")
    # The unrelated commit is not even read.
    assert answer["metadata"]["commits_read"] == 4


def test_the_text_output(repo, capsys):
    clean_up(repo)
    assert main(["history", "replicas", "-f", "prod.yaml", "--helm-major-version", "4"]) == 0
    first, second = (
        repo.git("log", "--format=%h", "--abbrev=7", f"--grep={s}") for s in ("Add", "Clean")
    )
    assert capsys.readouterr().out == (
        "History of replicas in repo with prod.yaml\n"
        "\n"
        f"2026-01-01  {first}  Sara  Add\n"
        "    5  (first version, prod.yaml:1)\n"
        "\n"
        f"2026-01-01  {second}  Omar  Clean up\n"
        "    5 -> 2\n"
        "        prod.yaml no longer sets it, so the chart's default is used (values.yaml:2)\n"
        "\n"
        "Now: 2  (values.yaml:2)\n"
        "2 commits changed it, of 4 that touch these files.\n"
    )


def test_without_a_key_every_change_is_listed(repo, capsys):
    clean_up(repo)
    repo.commit("Two", {"prod.yaml": "x: 2\nnew: true\n"})
    answer = ask(capsys, "-f", "prod.yaml")
    assert [(c["subject"], [v["key"] for v in c["values"]]) for c in answer["changes"]] == [
        ("Add", ["replicas", "x"]),
        ("Clean up", ["replicas"]),
        ("Two", ["new", "x"]),
    ]
    assert main(["history", "-f", "prod.yaml", "--helm-major-version", "4"]) == 0
    out = capsys.readouterr().out
    assert "first version: 2 values" in out and "    x  1 -> 2\n" in out


@pytest.mark.parametrize(
    ("change", "before", "after", "reason"),
    [
        ({"prod.yaml": "a: 9\n"}, 1, 9, "prod.yaml:1 sets it now, instead of the chart's default"),
        ({"values.yaml": "a: 7\n"}, 1, 7, "values.yaml:1 was changed"),
        ({"values.yaml": "b: 7\n"}, 1, None, "values.yaml no longer sets it"),
        ({"prod.yaml": "a: null\n"}, 1, None, "prod.yaml:1 sets it to null, so Helm removes it"),
        ({"values.yaml": 'a: "1"\n'}, 1, "1", "values.yaml:1 was changed"),
        ({"values.yaml": "a: true\n"}, 1, True, "values.yaml:1 was changed"),
        ({"last.yaml": "a: 3\n"}, 1, 3, "last.yaml:1 sets it now, instead of the chart's default"),
    ],
)
def test_the_reason(repo, capsys, change, before, after, reason):
    files = {
        "Chart.yaml": CHART,
        "values.yaml": "a: 1\n",
        "prod.yaml": "b: 1\n",
        "last.yaml": "c: 1\n",
    }
    repo.commit("Start", files)
    repo.commit("Change", change)
    answer = ask(capsys, "a", "-f", "prod.yaml", "-f", "last.yaml")
    assert steps(answer) == [("Start", None, 1), ("Change", before, after)]
    assert reasons(answer)[1] == reason


def test_one_file_takes_over_from_another(repo, capsys):
    files = {
        "Chart.yaml": CHART,
        "values.yaml": "a: 1\n",
        "base.yaml": "a: 2\n",
        "prod.yaml": "a: 3\n",
    }
    repo.commit("Start", files)
    repo.commit("Drop prod.yaml", {"prod.yaml": None})
    repo.commit("Again", {"prod.yaml": "a: 4\n"})
    answer = ask(capsys, "a", "-f", "base.yaml", "-f", "prod.yaml")
    assert steps(answer)[1:] == [("Drop prod.yaml", 3, 2), ("Again", 2, 4)]
    assert reasons(answer)[1:] == [
        "prod.yaml no longer sets it, so base.yaml is used (base.yaml:1)",
        "prod.yaml:1 sets it now, instead of base.yaml",
    ]


# --------------------------------------------------------------------------- keys
def test_sections_lists_and_names_with_dots(repo, capsys):
    text = "image: {tag: '1', name: web}\nhosts: [a, b]\nnotes:\n  example.com/x: '1'\n"
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": text})
    repo.commit("Tag", {"values.yaml": text.replace("tag: '1'", "tag: '2'")})
    repo.commit(
        "Host", {"values.yaml": text.replace("tag: '1'", "tag: '2'").replace("[a, b]", "[a, c]")}
    )
    repo.commit("Note", {"values.yaml": text.replace("x: '1'", "x: '2'")})
    section = ask(capsys, "image")
    assert [c["subject"] for c in section["changes"]] == ["Start", "Tag", "Note"]
    assert [v["key"] for c in section["changes"][1:] for v in c["values"]] == ["image.tag"] * 2
    assert steps(ask(capsys, "hosts"))[1:] == [
        ("Host", ["a", "b"], ["a", "c"]),
        ("Note", ["a", "c"], ["a", "b"]),
    ]
    item = ask(capsys, "hosts[1]")
    assert steps(item)[1:] == [("Host", "b", "c"), ("Note", "c", "b")]
    assert item["current"][0]["source"] == "values.yaml:2"
    for key in ("notes.example.com/x", r"notes.example\.com/x"):
        assert steps(ask(capsys, key))[1:] == [("Note", "1", "2")]


def test_a_value_that_is_gone_still_has_a_history(repo, capsys):
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\nold: 1\n"})
    repo.commit("Remove", {"values.yaml": "a: 1\n"})
    answer = ask(capsys, "old")
    assert steps(answer) == [("Start", None, 1), ("Remove", 1, None)]
    assert answer["current"] == []
    error = ask(capsys, "olt", code=1)["error"]
    assert "No commit has a value named 'olt'" in error
    assert "Did you mean 'image'" not in error


def test_key_and_chart_in_any_order(repo, capsys):
    repo.commit("Start", {"c/Chart.yaml": CHART, "c/values.yaml": "a: 1\n"})
    for words in (["a", "c"], ["c", "a"], ["a", "./c"], ["a", str(repo.root / "c")]):
        assert steps(ask(capsys, *words)) == [("Start", None, 1)]
    assert ask(capsys, "c")["metadata"]["key"] is None
    assert "one KEY and one CHART" in ask(capsys, "a", "b", "c", code=1)["error"]
    assert "one KEY and one CHART" in ask(capsys, "a", "b", code=1)["error"]


# --------------------------------------------------------------------------- merges
def test_a_merge_is_not_blamed_for_the_branch_it_brings_in(repo, capsys):
    start = "a: 1\n\n\n\n\nb: 1\n"
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": start})
    repo.git("checkout", "-q", "-b", "feature")
    repo.commit("On the branch", {"values.yaml": start.replace("b: 1", "b: 2")}, "Omar")
    repo.git("checkout", "-q", "main")
    repo.commit("On main", {"values.yaml": start.replace("a: 1", "a: 2")}, "Lina")
    repo.day += 1
    repo.git("merge", "-q", "--no-ff", "-m", "Merge", "feature")
    assert steps(ask(capsys, "a"))[1:] == [("On main", 1, 2)]
    assert steps(ask(capsys, "b"))[1:] == [("On the branch", 1, 2)]
    subjects = [c["subject"] for c in ask(capsys)["changes"]]
    assert sorted(subjects) == ["On main", "On the branch", "Start"]


@pytest.mark.parametrize(
    ("resolved", "expected"),
    [
        (3, [("On main", 1, 3)]),  # main won: the branch had no effect
        (2, [("On the branch", 1, 2)]),
        (9, [("On main", 1, 3), ("Merge", 3, 9)]),  # the merge itself chose another value
    ],
)
def test_a_conflict(repo, capsys, resolved, expected):
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\n"})
    repo.git("checkout", "-q", "-b", "feature")
    repo.commit("On the branch", {"values.yaml": "a: 2\n", "other": "1"})
    repo.git("checkout", "-q", "main")
    repo.commit("On main", {"values.yaml": "a: 3\n"})
    repo.git("merge", "-q", "--no-ff", "feature", check=False)
    repo.commit("Merge", {"values.yaml": f"a: {resolved}\n"})
    assert len(repo.git("rev-parse", "HEAD^@").split()) == 2
    assert steps(ask(capsys, "a"))[1:] == expected


# --------------------------------------------------------------------------- renames
def test_a_renamed_values_file_and_chart_are_followed(repo, capsys):
    chart = CHART + "description: a longer file is easier to recognise\n"
    repo.commit(
        "Start", {"Chart.yaml": chart, "values.yaml": "a: 1\n", "values-prod.yaml": "a: 2\n"}
    )
    repo.commit("Three", {"values-prod.yaml": "a: 3\n"})
    (repo.root / "envs").mkdir()
    repo.git("mv", "values-prod.yaml", "envs/prod.yaml")
    repo.commit("Move the file")
    repo.commit("Four", {"envs/prod.yaml": "a: 4\n"})
    (repo.root / "charts-of-ours").mkdir()
    for name in ("Chart.yaml", "values.yaml", "envs"):
        repo.git("mv", name, f"charts-of-ours/{name}")
    repo.commit("Move the chart")
    repo.commit("Five", {"charts-of-ours/envs/prod.yaml": "a: 5\n"})
    answer = ask(capsys, "a", "charts-of-ours", "-f", "charts-of-ours/envs/prod.yaml")
    assert steps(answer) == [("Start", None, 2), ("Three", 2, 3), ("Four", 3, 4), ("Five", 4, 5)]
    assert answer["metadata"]["complete"]


def test_a_rename_on_a_branch_beside_other_work(repo, capsys):
    big = "".join(f"k{n}: {n}\n" for n in range(20))
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\n", "old.yaml": big + "p: 1\n"})
    repo.commit("Before", {"old.yaml": big + "p: 2\n"})
    repo.git("checkout", "-q", "-b", "feature")
    repo.git("mv", "old.yaml", "new.yaml")
    repo.commit("Rename")
    repo.git("checkout", "-q", "main")
    repo.commit("On main", {"values.yaml": "a: 2\n"})
    repo.day += 1
    repo.git("merge", "-q", "--no-ff", "-m", "Merge", "feature")
    answer = ask(capsys, "-f", "new.yaml")
    assert [c["subject"] for c in answer["changes"]] == ["Start", "Before", "On main"]
    assert steps(ask(capsys, "p", "-f", "new.yaml")) == [("Start", None, 1), ("Before", 1, 2)]
    assert steps(ask(capsys, "a", "-f", "new.yaml")) == [("Start", None, 1), ("On main", 1, 2)]


# --------------------------------------------------------------------------- the folder today
def test_changes_that_are_not_committed_yet(repo, capsys):
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\n"})
    repo.write({"prod.yaml": "a: 2\n"})
    answer = ask(capsys, "a", "-f", "prod.yaml")
    assert steps(answer) == [("Start", None, 1), (None, 1, 2)]
    assert answer["changes"][1]["commit"] is None
    assert main(["history", "a", "-f", "prod.yaml", "--helm-major-version", "4"]) == 0
    assert "not committed yet\n    1 -> 2\n" in capsys.readouterr().out


def test_a_chart_that_was_never_committed(repo, capsys):
    repo.commit("Start", {"README.md": "x\n"})
    repo.write({"Chart.yaml": CHART, "values.yaml": "a: 1\n"})
    answer = ask(capsys, "a")
    assert steps(answer) == [(None, None, 1)] and answer["metadata"]["commits_read"] == 0


def test_set_options_count_at_every_commit(repo, capsys):
    clean_up(repo)
    answer = ask(capsys, "replicas", "-f", "prod.yaml", "--set", "replicas=3")
    assert steps(answer) == [("Add", None, 3)]
    assert answer["current"][0]["source"] == "--set[1]"


def test_a_values_file_from_elsewhere_is_used_as_it_is_today(repo, capsys, tmp_path):
    (tmp_path / "other.yaml").write_text("b: 9\n")
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\nb: 1\n"})
    repo.commit("Both", {"values.yaml": "a: 2\nb: 2\n"})
    answer = ask(capsys, "-f", str(tmp_path / "other.yaml"))
    assert [[v["key"] for v in c["values"]] for c in answer["changes"]] == [["a", "b"], ["a"]]
    assert "other.yaml" in answer["notes"][0] and "today" in answer["notes"][0]


def test_an_ignored_values_file_is_used_as_it_is_today(repo, capsys):
    repo.commit(
        "Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\n", ".gitignore": "secret.yaml\n"}
    )
    repo.write({"secret.yaml": "a: 5\n"})
    answer = ask(capsys, "a", "-f", "secret.yaml")
    assert steps(answer) == [("Start", None, 5)] and "secret.yaml" in answer["notes"][0]


def test_a_values_file_that_is_a_link(repo, capsys):
    repo.write({"Chart.yaml": CHART, "values.yaml": "a: 1\n", "envs/real.yaml": "a: 2\n"})
    (repo.root / "prod.yaml").symlink_to("envs/real.yaml")
    repo.commit("Start")
    repo.commit("Real", {"envs/real.yaml": "a: 3\n"})
    assert steps(ask(capsys, "a", "-f", "prod.yaml")) == [("Start", None, 2), ("Real", 2, 3)]


# --------------------------------------------------------------------------- broken commits
def test_a_broken_commit_is_skipped_and_named(repo, capsys):
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\n"})
    broken = repo.commit("Broken", {"values.yaml": "a: [1\n"})
    repo.commit("Fixed", {"values.yaml": "a: 2\n"})
    answer = ask(capsys, "a")
    assert steps(answer) == [("Start", None, 1), ("Fixed", 1, 2)]
    assert answer["changes"][1]["unreadable_before"] == [broken[:7]]
    assert broken[:7] in answer["notes"][0] and "Cannot parse YAML" in answer["notes"][0]
    assert main(["history", "a", "--helm-major-version", "4"]) == 0
    assert f"or in {broken[:7]}, which could not be read" in capsys.readouterr().out


def test_a_broken_file_today_is_an_error(repo, capsys):
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\n"})
    repo.write({"values.yaml": "a: [1\n"})
    assert "Cannot parse YAML" in ask(capsys, "a", code=1)["error"]


def test_the_first_versions_cannot_be_read(repo, capsys):
    repo.commit("Broken", {"Chart.yaml": CHART, "values.yaml": "a: [1\n"})
    repo.commit("Works", {"values.yaml": "a: 1\n"})
    answer = ask(capsys, "a")
    assert steps(answer) == [("Works", None, 1)] and answer["changes"][0]["first_version"]


# --------------------------------------------------------------------------- subcharts
SUB = "apiVersion: v2\nname: db\nversion: {}\n"
WITH_DB = CHART + "dependencies:\n  - {{name: db, version: {}, repository: https://example.test}}\n"


def test_the_default_of_a_committed_subchart(repo, capsys):
    files = {
        "Chart.yaml": WITH_DB.format("1.0.0"),
        "values.yaml": "a: 1\n",
        "charts/db/Chart.yaml": SUB.format("1.0.0"),
        "charts/db/values.yaml": "size: 1\n",
    }
    repo.commit("Start", files)
    repo.commit("Bigger", {"charts/db/values.yaml": "size: 2\n"})
    repo.commit("Ours", {"values.yaml": "a: 1\ndb: {size: 9}\n"})
    answer = ask(capsys, "db.size")
    assert steps(answer) == [("Start", None, 1), ("Bigger", 1, 2), ("Ours", 2, 9)]
    assert reasons(answer)[1:] == [
        "charts/db/values.yaml:1 was changed",
        "values.yaml:2 sets it now, instead of the subchart's default",
    ]


def test_subcharts_that_are_not_in_git(repo, capsys):
    repo.commit(
        "Start",
        {"Chart.yaml": WITH_DB.format("1.0.0"), "values.yaml": "a: 1\n", ".gitignore": "charts/\n"},
    )
    repo.commit("Upgrade", {"Chart.yaml": WITH_DB.format('"^2.0.0"'), "values.yaml": "a: 2\n"})
    # Not downloaded: only that chart's own defaults are missing, and the answer says so.
    answer = ask(capsys)
    assert [[v["key"] for v in c["values"]] for c in answer["changes"]] == [["a"], ["a"]]
    assert "charts/ is not in Git" in answer["notes"][0] and "db" in answer["notes"][0]
    # Downloaded: today's copy counts at every commit, whatever version was asked for then.
    repo.write({"charts/db/Chart.yaml": SUB.format("2.1.0"), "charts/db/values.yaml": "size: 7\n"})
    answer = ask(capsys, "db.size")
    assert steps(answer) == [("Start", None, 7)]
    assert "today's copy in charts/" in answer["notes"][0]


def test_a_switched_off_subchart_and_an_alias(repo, capsys):
    chart = CHART + (
        "dependencies:\n  - {name: db, version: 1.0.0, alias: main, condition: main.enabled}\n"
        "  - {name: db, version: 1.0.0, alias: copy}\n"
    )
    files = {
        "Chart.yaml": chart,
        "values.yaml": "main: {enabled: false}\n",
        "charts/db/Chart.yaml": SUB.format("1.0.0"),
        "charts/db/values.yaml": "size: 1\n",
    }
    repo.commit("Start", files)
    repo.commit("On", {"values.yaml": "main: {enabled: true}\n"})
    answer = ask(capsys)
    assert [(c["subject"], [v["key"] for v in c["values"]]) for c in answer["changes"]] == [
        ("Start", ["copy.size", "main.enabled"]),
        ("On", ["main.enabled", "main.size"]),
    ]


# --------------------------------------------------------------------------- secrets
def test_secrets_are_hidden_everywhere(repo, capsys):
    text = "password: {}\nurl: postgres://u:{}@db/x\nenv:\n  - {{name: API_TOKEN, value: {}}}\n"
    old, new = "canary-old-1", "canary-new-2"
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": text.format(old, old, old)})
    repo.commit("Rotate", {"values.yaml": text.format(new, new, new)})
    for words in ([], ["password"], ["url"], ["env"], ["env[0].value"]):
        for output in ("table", "json", "yaml"):
            assert main(["history", *words, "-o", output, "--helm-major-version", "4"]) == 0
            shown = "".join(capsys.readouterr())
            assert "canary" not in shown, (words, output)
            assert "Rotate" in shown, "a rotated secret is still a change"
    assert main(["history", "password", "--helm-major-version", "4"]) == 0
    assert "<redacted> -> <redacted>  (changed; both are hidden)" in capsys.readouterr().out
    assert main(["history", "password", "--no-redact", "--helm-major-version", "4"]) == 0
    out, err = capsys.readouterr()
    assert f'"{old}" -> "{new}"' in out and "redaction is OFF" in err


def test_a_broken_commit_does_not_show_its_content(repo, capsys):
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\n"})
    repo.commit("Broken", {"values.yaml": 'password: "canary\n'})
    repo.commit("Fixed", {"values.yaml": "a: 2\n"})
    assert "canary" not in json.dumps(ask(capsys))


def test_escapes_in_a_commit_are_not_sent_to_the_terminal(repo, capsys):
    repo.commit(
        "Red \x1b[31m text", {"Chart.yaml": CHART, "values.yaml": 'a: "\\e[31m"\n'}, "Ev\x1b[2Jil"
    )
    assert main(["history", "a", "--helm-major-version", "4"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\\x1b[31m text" in out


# --------------------------------------------------------------------------- the repository
def test_problems_are_explained(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert "has no Chart.yaml" in ask(capsys, "a", code=1)["error"]
    (tmp_path / "c").mkdir()
    (tmp_path / "c/Chart.yaml").write_text(CHART)
    assert "not in a Git repository" in ask(capsys, "a", "c", code=1)["error"]
    assert "Values file not found" in ask(capsys, "a", "c", "-f", "no.yaml", code=1)["error"]
    Repo(tmp_path / "c")
    assert "no commits yet" in ask(capsys, "a", "c", code=1)["error"]
    assert "1 or more" in ask(capsys, "a", "c", "--limit", "0", code=1)["error"]
    monkeypatch.setenv("PATH", str(tmp_path))
    assert "git was not found" in ask(capsys, "a", "c", code=1)["error"]


def test_a_shallow_clone_says_so(repo, capsys, tmp_path, monkeypatch):
    clean_up(repo)
    clone = tmp_path / "clone"
    repo.git("clone", "-q", "--depth", "2", f"file://{repo.root}", str(clone))
    monkeypatch.chdir(clone)
    answer = ask(capsys, "replicas", "-f", "prod.yaml")
    assert "git fetch --unshallow" in answer["notes"][-1]
    assert not answer["metadata"]["complete"]


def test_limit_stops_early(repo, capsys):
    repo.commit("0", {"Chart.yaml": CHART, "values.yaml": "a: 0\n"})
    for number in range(1, 8):
        repo.commit(str(number), {"values.yaml": f"a: {number}\n"})
    answer = ask(capsys, "a", "--limit", "2")
    assert steps(answer) == [("6", 5, 6), ("7", 6, 7)]
    assert not answer["metadata"]["complete"] and answer["metadata"]["commits_read"] <= 3


def test_from_a_subfolder_and_from_a_linked_worktree(repo, capsys, tmp_path, monkeypatch):
    repo.commit(
        "Start",
        {"deploy/c/Chart.yaml": CHART, "deploy/c/values.yaml": "a: 1\n", "deploy/p.yaml": "a: 2\n"},
    )
    monkeypatch.chdir(repo.root / "deploy")
    assert steps(ask(capsys, "a", "c", "-f", "p.yaml")) == [("Start", None, 2)]
    repo.git("worktree", "add", "-q", str(tmp_path / "wt"))
    monkeypatch.chdir(tmp_path / "wt/deploy/c")
    assert steps(ask(capsys, "a", "-f", "../p.yaml")) == [("Start", None, 2)]


def test_the_variables_of_a_git_hook_do_not_mislead_it(repo, capsys, tmp_path, monkeypatch):
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\n"})
    other = Repo(tmp_path / "other")
    other.commit("Other", {"x": "1"})
    monkeypatch.setenv("GIT_DIR", str(other.root / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other.root / ".git/index"))
    assert steps(ask(capsys, "a")) == [("Start", None, 1)]


def test_nothing_in_the_repository_is_run_or_changed(repo, capsys, tmp_path):
    repo.commit(
        "Start",
        {
            "Chart.yaml": CHART,
            "values.yaml": "a: 1\n",
            ".gitattributes": "*.yaml filter=evil diff=evil\n",
        },
    )
    (repo.root / "envs").mkdir()
    repo.git("mv", "values.yaml", "envs/v.yaml")
    repo.commit("Move")
    repo.commit("Change", {"envs/v.yaml": "a: 2\n", "values.yaml": "b: 1\n"})
    marker = tmp_path / "it-ran"
    evil = tmp_path / "evil.sh"
    evil.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n")
    evil.chmod(0o755)
    for name in (
        "core.fsmonitor",
        "core.pager",
        "core.sshCommand",
        "diff.external",
        "gpg.program",
        "filter.evil.clean",
        "filter.evil.smudge",
        "filter.evil.process",
        "diff.evil.command",
        "diff.evil.textconv",
    ):
        repo.git("config", name, str(evil))
    repo.git("config", "log.showSignature", "true")
    for hook in ("post-index-change", "reference-transaction", "post-checkout"):
        path = repo.root / ".git/hooks" / hook
        path.parent.mkdir(exist_ok=True)
        shutil.copy(evil, path)

    def content():
        return {
            p: (p.stat().st_mtime_ns, p.read_bytes()) for p in repo.root.rglob("*") if p.is_file()
        }

    before = content()
    assert steps(ask(capsys, "a", "-f", "envs/v.yaml"))[-1] == ("Change", 1, 2)
    assert not marker.exists()
    assert content() == before


def test_many_commits_do_not_start_many_programs(repo, capsys, monkeypatch):
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 0\n"})
    for number in range(1, 40):
        repo.commit(str(number), {"values.yaml": f"a: {number}\n"})
    started = []
    real = subprocess.Popen.__init__

    def count(self, *args, **kwargs):
        started.append(args)
        real(self, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", count)
    assert len(steps(ask(capsys, "a"))) == 40
    assert len(started) < 20


# --------------------------------------------------------------------------- the slow check
FILES = ("values.yaml", "base.yaml", "prod.yaml")
PRODUCTION = ("envs/live.yaml", "prod.yaml")
HELM4 = ("--helm-major-version", "4")
OPTIONS = ("-f", "base.yaml", "-f", "prod.yaml")


def random_values(rng: random.Random) -> str:
    lines = []
    for key in "abc":
        kind = rng.randrange(6)
        if kind == 1:
            lines.append(f"{key}: {rng.randrange(3)}")
        elif kind == 2:
            lines.append(f"{key}: null")
        elif kind == 3:
            lines.append(f"{key}: {{x: {rng.randrange(3)}, y: {rng.randrange(2)}}}")
        elif kind == 4:
            lines.append(f"{key}: [{rng.randrange(3)}]")
    return "\n".join(lines) + "\n" if lines else "{}\n"


def values_at(repo: Repo, commit: str, folder: Path, capsys) -> dict[str, object]:
    """What the main command says about a checkout of one commit."""
    folder.mkdir()
    for name in ("Chart.yaml", *FILES):
        (folder / name).write_text(repo.git("show", f"{commit}:{name}") + "\n")
    files = [str(folder / n) if n.endswith(".yaml") else n for n in OPTIONS]
    capsys.readouterr()
    assert main([str(folder), *files, "--helm-major-version", "4", "-o", "json"]) == 0
    rows = json.loads(capsys.readouterr().out)["values"]
    return {row["key"]: row["value"] for row in rows}


@pytest.mark.parametrize("seed", range(12))
def test_same_answer_as_the_main_command_on_every_commit(repo, capsys, tmp_path, seed):
    rng = random.Random(seed)
    commits = [repo.commit("0", {"Chart.yaml": CHART, **{n: random_values(rng) for n in FILES}})]
    for number in range(1, 9):
        changed = rng.sample(FILES, rng.randrange(1, 3))
        commits.append(repo.commit(str(number), {n: random_values(rng) for n in changed}))
    states = [values_at(repo, c, tmp_path / f"at{i}", capsys) for i, c in enumerate(commits)]

    expected = {}
    for number, (old, new) in enumerate(zip([{}, *states[:-1]], states, strict=True)):
        for key in {**old, **new}:
            if json.dumps(old.get(key, "-")) != json.dumps(new.get(key, "-")):
                expected[number, key] = (old.get(key), new.get(key))
    answer = ask(capsys, *OPTIONS)
    found = {
        (int(change["subject"]), value["key"]): (value["before"]["value"], value["after"]["value"])
        for change in answer["changes"]
        for value in change["values"]
    }
    assert found == expected
    assert {row["key"]: row["value"] for row in answer["current"]} == states[-1]


@pytest.mark.parametrize("seed", range(8))
def test_the_changes_of_a_value_form_one_chain_through_merges(repo, capsys, seed):
    """With random branches and merges: each change starts at the value the one before left."""
    rng = random.Random(100 + seed)
    repo.commit("start", {"Chart.yaml": CHART, **{n: random_values(rng) for n in FILES}})
    for round_ in range(3):
        repo.git("checkout", "-q", "-b", f"b{round_}")
        for number in range(rng.randrange(1, 3)):
            repo.commit(f"b{round_}.{number}", {rng.choice(FILES): random_values(rng)})
        repo.git("checkout", "-q", "main")
        for number in range(rng.randrange(1, 3)):
            repo.commit(f"m{round_}.{number}", {rng.choice(FILES): random_values(rng)})
        repo.git("merge", "-q", "--no-ff", "--no-commit", f"b{round_}", check=False)
        resolved = {n: random_values(rng) for n in FILES if "<<<<" in (repo.root / n).read_text()}
        repo.commit(f"merge{round_}", resolved)
    answer = ask(capsys, *OPTIONS)
    last: dict[str, object] = {}
    for change in answer["changes"]:
        for value in change["values"]:
            assert value["before"] == last.get(
                value["key"], {"present": False, "value": None, "source": None}
            ) or (value["before"]["value"] == last[value["key"]]["value"]), (
                change["subject"],
                value["key"],
            )
            last[value["key"]] = value["after"]
    now = {row["key"]: row["value"] for row in answer["current"]}
    assert {k: v["value"] for k, v in last.items() if v["present"]} == now


# --------------------------------------------------------------------------- found in review
def test_a_merge_of_a_rename_and_an_edit(repo, capsys):
    repo.commit(
        "Start", {"c/Chart.yaml": CHART, "c/values.yaml": "a: 1\n", "c/prod.yaml": "a: 5\n"}
    )
    repo.git("checkout", "-q", "-b", "side")
    repo.git("mv", "c/prod.yaml", "c/production.yaml")
    repo.commit("Rename")
    repo.git("checkout", "-q", "main")
    repo.commit("Seven", {"c/prod.yaml": "a: 7\n"}, "Mia")
    repo.day += 1
    repo.git("merge", "-q", "--no-ff", "-m", "Merge", "side", author="Max")
    answer = ask(capsys, "a", "c", "-f", "c/production.yaml")
    assert steps(answer) == [("Start", None, 5), ("Seven", 5, 7)]
    assert answer["changes"][1]["author"] == "Mia"
    assert "c/production.yaml was c/prod.yaml" in " ".join(answer["notes"])


def test_an_old_branch_is_merged_after_the_chart_moved(repo, capsys):
    text = "a: 1\n\n\n\nb: 1\n"
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": text, "t/x.yaml": "x: 1\n"})
    repo.git("checkout", "-q", "-b", "old")
    repo.commit("On the old branch", {"values.yaml": text.replace("b: 1", "b: 2")})
    repo.git("checkout", "-q", "main")
    (repo.root / "deploy").mkdir()
    for name in ("Chart.yaml", "values.yaml", "t"):
        repo.git("mv", name, f"deploy/{name}")
    repo.commit("Move")
    repo.commit("After the move", {"deploy/values.yaml": text.replace("a: 1", "a: 2")})
    repo.day += 1
    repo.git("merge", "-q", "--no-ff", "-m", "Merge", "old")
    assert (repo.root / "deploy/values.yaml").read_text() == "a: 2\n\n\n\nb: 2\n"
    assert steps(ask(capsys, "a", "deploy")) == [("Start", None, 1), ("After the move", 1, 2)]
    assert steps(ask(capsys, "b", "deploy")) == [("Start", None, 1), ("On the old branch", 1, 2)]
    subjects = [change["subject"] for change in ask(capsys, "deploy")["changes"]]
    assert subjects == ["Start", "On the old branch", "After the move"] or subjects == [
        "Start",
        "After the move",
        "On the old branch",
    ]


def test_a_moved_chart_with_a_rewritten_chart_file(repo, capsys):
    values = "".join(f"k{n}: {n}\n" for n in range(9))
    repo.commit("Start", {"old/Chart.yaml": CHART, "old/values.yaml": values})
    repo.write(
        {"new/Chart.yaml": "apiVersion: v2\nname: other\nversion: 9.9.9\ntype: application\n"}
    )
    repo.git("mv", "old/values.yaml", "new/values.yaml")
    repo.git("rm", "-qf", "old/Chart.yaml")
    repo.commit("Move and rename")
    assert steps(ask(capsys, "k1", "new")) == [("Start", None, 1)]


def test_a_rename_that_is_not_committed(repo, capsys):
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\n", "prod.yaml": "a: 5\n"})
    repo.commit("Six", {"prod.yaml": "a: 6\n"})
    repo.git("mv", "prod.yaml", "live.yaml")
    answer = ask(capsys, "a", "-f", "live.yaml")
    assert steps(answer) == [("Start", None, 5), ("Six", 5, 6)]
    assert "live.yaml was prod.yaml in the last commit" in answer["notes"][0]


@pytest.mark.parametrize("broken", ["Before", "Rename"])
def test_a_rename_beside_a_broken_commit(repo, capsys, broken):
    filler = "".join(f"k{n}: {n}\n" for n in range(20))
    good, bad = filler + "a: 5\n", filler + "a: [5\n"
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\n", "old.yaml": good})
    repo.commit("Before", {"old.yaml": bad if broken == "Before" else good + "b: 1\n"})
    repo.git("mv", "old.yaml", "new.yaml")
    repo.commit("Rename", {"new.yaml": bad if broken == "Rename" else good})
    repo.commit("After", {"new.yaml": good + "c: 1\n"})
    assert steps(ask(capsys, "a", "-f", "new.yaml")) == [("Start", None, 5)]


def test_when_no_commit_can_be_read_it_says_so(repo, capsys):
    repo.commit("Encrypted", {"Chart.yaml": CHART, "values.yaml": "a: 1\n"})
    (repo.root / "values.yaml").write_bytes(b"\x00GITCRYPT\x00\xff\xfe")
    repo.git("add", "-A")
    repo.git("commit", "-q", "--amend", "-m", "Encrypted")
    repo.write({"values.yaml": "a: 1\n"})  # as after git-crypt unlock
    error = ask(capsys, "a", code=1)["error"]
    assert "None of the 1 commits that touch these files can be read" in error


def test_the_date_is_when_it_was_committed_here(repo, capsys):
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\n"})
    repo.write({"values.yaml": "a: 2\n"})
    repo.day += 48  # written two days ago, rebased today
    repo.git("commit", "-qam", "Rebased", "--date", "2026-01-01T00:00:00+00:00")
    assert ask(capsys, "a")["changes"][1]["date"].startswith("2026-01-03")


# ----- links
def test_a_link_that_a_commit_points_at_another_file(repo, capsys):
    repo.write(
        {"Chart.yaml": CHART, "values.yaml": "a: 1\n", "v1.yaml": "a: 5\n", "v2.yaml": "a: 6\n"}
    )
    (repo.root / "prod.yaml").symlink_to("v1.yaml")
    repo.commit("Start")
    repo.commit("Edit v1", {"v1.yaml": "a: 7\n"})
    (repo.root / "prod.yaml").unlink()
    (repo.root / "prod.yaml").symlink_to("v2.yaml")
    repo.commit("Switch")
    repo.commit("Unrelated", {"README.md": "x\n"})
    answer = ask(capsys, "a", "-f", "prod.yaml")
    assert steps(answer) == [("Start", None, 5), ("Edit v1", 5, 7), ("Switch", 7, 6)]
    assert answer["metadata"]["commits_read"] == 3


def test_links_inside_the_chart(repo, capsys):
    files = {
        "Chart.yaml": WITH_DB.format("1.0.0"),
        "defaults/v.yaml": "a: 1\n",
        "vendor/db/Chart.yaml": SUB.format("1.0.0"),
        "vendor/db/values.yaml": "size: 1\n",
    }
    repo.write(files)
    (repo.root / "values.yaml").symlink_to("defaults/v.yaml")
    (repo.root / "charts").mkdir()
    (repo.root / "charts/db").symlink_to("../vendor/db")
    repo.commit("Start")
    repo.commit("Default", {"defaults/v.yaml": "a: 2\n"})
    repo.commit("Vendor", {"vendor/db/values.yaml": "size: 2\n"})
    assert steps(ask(capsys, "a")) == [("Start", None, 1), ("Default", 1, 2)]
    assert steps(ask(capsys, "db.size")) == [("Start", None, 1), ("Vendor", 1, 2)]


def test_a_dependency_that_was_a_link_out_of_the_chart(repo, capsys):
    repo.write(
        {
            "c/Chart.yaml": WITH_DB.format("1.0.0"),
            "c/values.yaml": "a: 1\n",
            "db/Chart.yaml": SUB.format("1.0.0"),
            "db/values.yaml": "size: 1\n",
        }
    )
    (repo.root / "c/charts").mkdir()
    (repo.root / "c/charts/db").symlink_to("../../db")
    repo.commit("Linked")
    (repo.root / "c/charts/db").unlink()
    repo.commit(
        "Copied",
        {"c/charts/db/Chart.yaml": SUB.format("1.0.0"), "c/charts/db/values.yaml": "size: 2\n"},
    )
    assert steps(ask(capsys, "db.size", "c")) == [("Linked", None, 1), ("Copied", 1, 2)]


# ----- subcharts
def test_a_dependency_of_a_subchart_that_git_ignores(repo, capsys):
    api = (
        "apiVersion: v2\nname: api\nversion: 1.0.0\ndependencies:\n  - {name: db, version: 1.0.0}\n"
    )
    files = {
        "Chart.yaml": CHART + "dependencies:\n  - {name: api, version: 1.0.0}\n",
        "values.yaml": "a: 1\n",
        ".gitignore": "charts/api/charts/\n",
        "charts/api/Chart.yaml": api,
        "charts/api/values.yaml": "port: 1\n",
    }
    repo.commit("Start", files)
    repo.commit("Port", {"charts/api/values.yaml": "port: 2\n"})
    repo.write({"charts/api/charts/db/Chart.yaml": SUB.format("1.0.0")})
    repo.write({"charts/api/charts/db/values.yaml": "size: 7\n"})
    answer = ask(capsys)
    assert steps(ask(capsys, "api.port")) == [("Start", None, 1), ("Port", 1, 2)]
    assert steps(ask(capsys, "api.db.size")) == [("Start", None, 7)]
    assert [c["subject"] for c in answer["changes"]] == ["Start", "Port"]
    assert "today's copy in charts/ is used at every commit: db" in answer["notes"][0]


def test_strange_dependencies_are_skipped_not_fatal(repo, capsys):
    keep = {"charts/db/.gitkeep": "", "values.yaml": "a: 1\n"}
    repo.commit("Empty folder", {"Chart.yaml": WITH_DB.format("1.0.0"), **keep})
    long = CHART + f"dependencies:\n  - {{name: {'x' * 300}, version: 1.0.0}}\n"
    broken = repo.commit("Long name", {"Chart.yaml": long, "values.yaml": "a: 2\n"})
    repo.commit("Fixed", {"Chart.yaml": CHART, "values.yaml": "a: 3\n", "charts/db/.gitkeep": None})
    answer = ask(capsys, "a")
    assert steps(answer) == [("Empty folder", None, 1), ("Fixed", 1, 3)]
    assert broken[:7] in " ".join(answer["notes"])
    assert "/tmp" not in json.dumps(answer["notes"])


def test_helmignore_counts_at_every_commit(repo, capsys):
    files = {
        "Chart.yaml": CHART,
        "values.yaml": "a: 1\n",
        ".helmignore": "charts/old/\n",
        "charts/old/Chart.yaml": SUB.format("1.0.0").replace("db", "old"),
        "charts/old/values.yaml": "x: 1\n",
    }
    repo.commit("Start", files)
    assert [[v["key"] for v in c["values"]] for c in ask(capsys)["changes"]] == [["a"]]
    repo.commit("Ignore the defaults", {".helmignore": "charts/old/\nvalues.yaml\n"})
    assert steps(ask(capsys, "a")) == [("Start", None, 1), ("Ignore the defaults", 1, None)]


def test_only_the_copies_that_helm_makes_of_global_are_left_out(repo, capsys):
    values = "global: {region: eu}\nsettings:\n  global: {region: eu}\n"
    files = {
        "Chart.yaml": WITH_DB.format("1.0.0"),
        "values.yaml": values,
        "charts/db/Chart.yaml": SUB.format("1.0.0"),
        "charts/db/values.yaml": "size: 1\n",
    }
    repo.commit("Start", files)
    repo.commit(
        "Ours", {"values.yaml": values.replace("  global: {region: eu}", "  global: {region: us}")}
    )
    repo.commit("Real", {"values.yaml": values.replace("eu", "us")})
    assert steps(ask(capsys, "settings.global.region"))[1:] == [("Ours", "eu", "us")]
    everything = ask(capsys)["changes"]
    assert [v["key"] for v in everything[1]["values"]] == ["settings.global.region"]
    assert [v["key"] for v in everything[2]["values"]] == ["global.region"]
    assert steps(ask(capsys, "db.global.region"))[1:] == [("Real", "eu", "us")]


# ----- reasons
@pytest.mark.parametrize(
    ("key", "defaults", "before", "after", "reason"),
    [
        ("a.b", "a: {b: 1}\n", "x: 1\n", "a: 5\n", "prod.yaml:1 replaces all of a"),
        ("a.b", "a: {b: 1}\n", "a: 5\n", "x: 1\n",
         "prod.yaml no longer replaces all of a, so the chart's default is used (values.yaml:1)"),
        ("a", "a: {b: 1}\n", "a: 5\n", "x: 1\n",
         "prod.yaml no longer sets one value here; it is a section now"),
        ("a", "a: 1\n", "a: null\n", "x: 1\n",
         "prod.yaml no longer removes it with null, "
         "so the chart's default is used (values.yaml:1)"),
        ("a.b", "a: {b: 1}\n", "x: 1\n", "a: null\n",
         "prod.yaml:1 sets a to null, so Helm removes it"),
    ],
)  # fmt: skip
def test_the_reason_when_a_section_or_null_is_involved(
    repo, capsys, key, defaults, before, after, reason
):
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": defaults, "prod.yaml": before})
    repo.commit("Change", {"prod.yaml": after})
    last = ask(capsys, key, "-f", "prod.yaml")["changes"][-1]
    assert last["subject"] == "Change"
    assert [v["reason"] for v in last["values"] if v["key"] == key] == [reason]


def test_a_removed_chart(repo, capsys):
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\n"})
    repo.commit("Remove", {"Chart.yaml": None})
    repo.commit("Back", {"Chart.yaml": CHART})
    answer = ask(capsys, "a")
    assert steps(answer) == [("Start", None, 1), ("Remove", 1, None), ("Back", None, 1)]
    assert reasons(answer)[1] == "the chart was removed"


# ----- keys and paths
def test_a_deleted_name_with_dots(repo, capsys):
    repo.commit(
        "Start", {"Chart.yaml": CHART, "values.yaml": "notes:\n  example.com/x: 1\n  y: 1\n"}
    )
    repo.commit("Remove", {"values.yaml": "notes:\n  y: 1\n"})
    assert steps(ask(capsys, "notes.example.com/x")) == [("Start", None, 1), ("Remove", 1, None)]


def test_a_chart_path_through_dots_and_links(repo, capsys, tmp_path, monkeypatch):
    repo.commit(
        "Start", {"c/Chart.yaml": CHART, "c/values.yaml": "a: 1\n", "envs/p.yaml": "a: 2\n"}
    )
    monkeypatch.chdir(repo.root / "envs")
    assert steps(ask(capsys, "a", "../c", "-f", "p.yaml")) == [("Start", None, 2)]
    (tmp_path / "link").symlink_to(repo.root)
    monkeypatch.chdir(tmp_path)
    assert steps(ask(capsys, "a", "link/c", "-f", "link/envs/p.yaml")) == [("Start", None, 2)]


def test_empty_values_have_no_source_none(repo, capsys):
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: {}\nb: {c: {}}\n"})
    assert main(["history", "b", "--helm-major-version", "4"]) == 0
    assert "None" not in capsys.readouterr().out


# ----- the clone
def test_a_partial_clone_names_the_cause(repo, capsys, tmp_path, monkeypatch):
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\n"})
    repo.commit("Two", {"values.yaml": "a: 2\n"})
    repo.git("config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "clone"
    repo.git("clone", "-q", "--filter=blob:none", f"file://{repo.root}", str(clone))
    monkeypatch.chdir(clone)
    assert "this is a partial clone" in ask(capsys, "a", code=1)["error"]


def test_a_shallow_clone_with_a_limit_that_was_not_reached(repo, capsys, tmp_path, monkeypatch):
    clean_up(repo)
    clone = tmp_path / "clone"
    repo.git("clone", "-q", "--depth", "2", f"file://{repo.root}", str(clone))
    monkeypatch.chdir(clone)
    assert main(["history", "--limit", "50", "--helm-major-version", "4"]) == 0
    out = capsys.readouterr().out
    assert "shallow clone" in out and "--limit is" not in out


def test_settings_that_would_hide_renames_or_names(repo, capsys):
    repo.commit(
        "Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\n", "old.yaml": "a: 5\n"}, "Zoë"
    )
    repo.git("mv", "old.yaml", "new.yaml")
    repo.commit("Move")
    for name, value in (
        ("diff.renameLimit", "1"),
        ("diff.renames", "false"),
        ("i18n.logOutputEncoding", "latin1"),
    ):
        repo.git("config", name, value)
    answer = ask(capsys, "a", "-f", "new.yaml")
    assert steps(answer) == [("Start", None, 5)] and answer["changes"][0]["author"] == "Zoë"


def test_ctrl_c_ends_quietly(repo, monkeypatch, capsys):
    from helm_valuetrace.history import replay

    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": "a: 1\n"})

    def interrupted(*_):
        raise KeyboardInterrupt

    monkeypatch.setattr(replay._Reader, "_search", interrupted)
    assert main(["history", "a", "--helm-major-version", "4"]) == 130
    assert capsys.readouterr().err == ""


def test_a_large_chart_does_not_take_quadratic_time(repo, capsys):
    text = "".join(f"key{n}: {n}\n" for n in range(3000))
    repo.commit("Start", {"Chart.yaml": CHART, "values.yaml": text})
    repo.commit("One", {"values.yaml": text.replace("key7: 7", "key7: 8")})
    start = time.monotonic()
    assert steps(ask(capsys, "key7")) == [("Start", None, 7), ("One", 7, 8)]
    assert time.monotonic() - start < 15  # about 2 seconds; it was 30


def _grow(repo: Repo, rng: random.Random) -> None:
    """A random history of branches and merges, some of which move the production file."""
    filler = "".join(f"# line {n} of the production file\n" for n in range(20))
    old, new = "prod.yaml", "envs/live.yaml"
    where = {"main": old}

    def change(branch: str, subject: str, move: bool = False) -> None:
        files: dict[str, str | None] = {}
        texts = {name: random_values(rng) for name in ("values.yaml", "prod")}
        picked = rng.choice(["values.yaml", "prod"])
        if picked == "values.yaml":
            files["values.yaml"] = texts["values.yaml"]
        if move and where[branch] == old:
            (repo.root / "envs").mkdir(exist_ok=True)
            repo.git("mv", old, new)
            where[branch] = new
        if picked == "prod":
            files[where[branch]] = filler + texts["prod"]
        repo.commit(subject, files)

    start = {"values.yaml": random_values(rng), old: filler + random_values(rng)}
    repo.commit("start", {"Chart.yaml": CHART, **start})
    for number in range(4):
        side = f"side{number}"
        repo.git("checkout", "-q", "-b", side)
        where[side] = where["main"]
        moves = [rng.random() < 0.3 for _ in range(4)]
        for step in range(2):
            change(side, f"{side}.{step}", moves[step])
        repo.git("checkout", "-q", "main")
        for step in range(2):
            change("main", f"main{number}.{step}", moves[2 + step])
        repo.git("merge", "-q", "--no-ff", "--no-commit", side, check=False)
        texts = [repo.git("show", f"{b}:{where[b]}") + "\n" for b in ("main", side)]
        defaults = [repo.git("show", f"{b}:values.yaml") + "\n" for b in ("main", side)]
        where["main"] = new if new in (where["main"], where[side]) else old
        for name in (old, new):
            (repo.root / name).unlink(missing_ok=True)
        repo.commit(
            f"merge{number}",
            {"values.yaml": rng.choice(defaults), where["main"]: rng.choice(texts)},
        )


@pytest.mark.parametrize("seed", range(12))
def test_every_change_is_true_through_merges_and_renames(repo, capsys, tmp_path, seed):
    """Each change is compared with checkouts of the commit it names and of its parents."""
    _grow(repo, random.Random(seed))
    states: dict[str, dict[str, object]] = {}

    def state(commit: str) -> dict[str, object]:
        if commit not in states:
            folder = tmp_path / commit
            folder.mkdir()
            names = repo.git("ls-tree", "-r", "--name-only", commit).split()
            for name in names:
                (folder / Path(name).name).write_text(repo.git("show", f"{commit}:{name}") + "\n")
            production = next(str(folder / Path(n).name) for n in names if n in PRODUCTION)
            capsys.readouterr()
            assert main([str(folder), "-f", production, *HELM4, "-o", "json"]) == 0
            rows = json.loads(capsys.readouterr().out)["values"]
            states[commit] = {row["key"]: row["value"] for row in rows}
        return states[commit]

    def same(left: object, right: object) -> bool:
        return json.dumps(left) == json.dumps(right)

    name = next(name for name in PRODUCTION if (repo.root / name).exists())
    answer = ask(capsys, "-f", name)
    last: dict[str, object] = {}
    for change in answer["changes"]:
        here = state(change["commit"])
        parents = [state(c) for c in repo.git("rev-parse", change["commit"] + "^@").split()]
        for value in change["values"]:
            key = value["key"]
            old, new = (
                value[side]["value"] if value[side]["present"] else "absent"
                for side in ("before", "after")
            )
            told = (change["subject"], key, old, new)
            assert same(new, here.get(key, "absent")), told
            assert not any(same(new, parent.get(key, "absent")) for parent in parents), told
            assert not parents or any(same(old, p.get(key, "absent")) for p in parents), told
            assert same(old, last.get(key, "absent")), told
            last[key] = new
    now = {key: value for key, value in last.items() if value != "absent"}
    assert same(dict(sorted(now.items())), dict(sorted(state(answer["metadata"]["head"]).items())))
