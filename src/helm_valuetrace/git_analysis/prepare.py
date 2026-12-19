"""Select resolver inputs from raw trees; do not export templates or whole repositories."""

from __future__ import annotations

from helm_valuetrace.parsers.set_parser import (
    _split_assignments,
    _split_key_value,
    _unescape_value,
)
from helm_valuetrace.snapshot_analysis import AnalysisOutcome, SnapshotConfig

from .models import GitAnalysisError, component_valid, git_path


def tree_entries(reader, oid):
    data = reader.read(oid, "tree", reader.budget.preparation.max_tree_bytes)
    result = {}
    offset = 0
    oid_bytes = 20 if reader.repository.object_format == "sha1" else 32
    while offset < len(data):
        reader.budget.entry()
        space = data.find(b" ", offset)
        end = data.find(b"\0", space + 1)
        if space < offset or end < space or end - space > 4096 or end + 1 + oid_bytes > len(data):
            raise GitAnalysisError("INVALID_GIT_TREE")
        mode = data[offset:space]
        if mode not in (b"40000", b"100644", b"100755", b"120000", b"160000"):
            raise GitAnalysisError("INVALID_GIT_TREE_MODE")
        try:
            name = data[space + 1 : end].decode("utf-8")
        except UnicodeError:
            raise GitAnalysisError("UNSUPPORTED_GIT_FILENAME") from None
        if not component_valid(name) or name in result:
            raise GitAnalysisError("INVALID_GIT_TREE_PATH")
        result[name] = (mode, data[end + 1 : end + 1 + oid_bytes].hex())
        offset = end + 1 + oid_bytes
    return result


class SnapshotPreparer:
    def __init__(self, reader, tree, destination):
        self.reader = reader
        self.root_tree = tree
        self.destination = destination
        self.destination.mkdir()
        self.files = set()
        # Cache only the root/navigation trees for this side; all bytes are bounded.
        self.trees = {}

    def entries(self, oid, depth):
        self.reader.budget.depth(depth)
        if oid not in self.trees:
            self.trees[oid] = tree_entries(self.reader, oid)
        return self.trees[oid]

    def find(self, parts):
        oid = self.root_tree
        if not parts:
            return b"40000", oid
        for index, part in enumerate(parts):
            entry = self.entries(oid, index).get(part)
            if entry is None:
                return None
            mode, oid = entry
            if index < len(parts) - 1 and mode != b"40000":
                raise GitAnalysisError("UNSUPPORTED_GIT_ENTRY")
        return mode, oid

    def file(self, parts, entry, *, required=True):
        if entry is None:
            if required:
                raise GitAnalysisError("MISSING_GIT_PATH")
            return
        mode, oid = entry
        if mode not in (b"100644", b"100755"):
            raise GitAnalysisError("UNSUPPORTED_GIT_ENTRY")
        if parts in self.files:
            return
        self.reader.budget.depth(len(parts))
        kind, size = self.reader.info(oid)
        if kind != "blob":
            raise GitAnalysisError("INVALID_GIT_OBJECT_TYPE")
        self.reader.budget.file(size)
        target = self.destination.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as output:
            self.reader.read(oid, "blob", self.reader.budget.analysis.max_file_bytes, output)
        target.chmod(0o400)  # Executable Git modes are never reproduced.
        self.files.add(parts)

    def chart(self, parts, entry, experimental, *, required=True):
        if entry is None:
            raise GitAnalysisError("MISSING_GIT_CHART")
        mode, oid = entry
        if mode != b"40000":
            if parts and parts[-1].lower().endswith((".tgz", ".tar.gz")):
                self.file(parts, entry)
                return
            raise GitAnalysisError("UNSUPPORTED_GIT_CHART")
        self.reader.budget.depth(len(parts))
        self.destination.joinpath(*parts).mkdir(parents=True, exist_ok=True)
        entries = self.entries(oid, len(parts))
        if not required and "Chart.yaml" not in entries:
            return  # Existing resolver ignores undeclared non-chart directories.
        for filename in ("Chart.yaml", "values.yaml", "values.schema.json"):
            self.file((*parts, filename), entries.get(filename), required=filename == "Chart.yaml")
        if experimental and "charts" in entries:
            child_mode, child_tree = entries["charts"]
            if child_mode != b"40000":
                raise GitAnalysisError("UNSUPPORTED_GIT_DEPENDENCY")
            children = self.entries(child_tree, len(parts) + 1)
            for name, child in sorted(children.items()):
                if child[0] != b"40000":
                    if child[0] in (b"100644", b"100755") and not name.lower().endswith(
                        (".tgz", ".tar.gz")
                    ):
                        continue
                    raise GitAnalysisError(
                        "UNSUPPORTED_GIT_DEPENDENCY", AnalysisOutcome.CHART_ERROR
                    )
                self.chart((*parts, "charts", name), child, True, required=False)

    def prepare(self, config, experimental):
        chart = git_path(config["chart"], root=True)
        self.chart(chart, self.find(chart), experimental)
        paths = [git_path(value) for value in config["values"]]
        if config["reference_values"] is not None:
            paths.append(git_path(config["reference_values"]))
        for argument in config["setters"]["set_file"]:
            for assignment in _split_assignments(argument):
                _key, filename = _split_key_value(assignment)
                paths.append(git_path(_unescape_value(filename)))
        for path in paths:
            self.file(path, self.find(path))
        from helm_valuetrace.snapshot_analysis import SetterInputs

        return SnapshotConfig(
            self.destination,
            "/".join(chart) or ".",
            tuple(config["values"]),
            SetterInputs(**{key: tuple(value) for key, value in config["setters"].items()}),
            config["helm_major_version"],
            config["reference_values"],
            logical_chart="/".join(chart) or ".",
        )
