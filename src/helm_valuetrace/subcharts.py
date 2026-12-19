"""
Subchart and dependency support for Helm ValueTrace.

Supports:
- Local subcharts in charts/ directory (pre-fetched dependencies)
- Dependency metadata and alias mapping from Chart.yaml
- Hierarchical value coalescing (child defaults -> parent overrides -> user overrides -> CLI)
- Global values (.global) propagation to all subcharts
- Recursive nested subcharts (parent -> child -> grandchild)
- Version ranges, repeated aliases, tags, condition lists and import-values
- Strict error checking with ChartError (missing deps, duplicate aliases, malformed YAML)
"""

from __future__ import annotations

import copy
import re
import tempfile
from pathlib import Path
from typing import Any

from .core import ChartError, PathKey, ValueTraceError, load_values_file
from .fileio import directory_entries, open_local
from .helm_merge import import_paths, version_matches
from .models import SubchartInfo

MAX_PACKAGES = 128

__all__ = [
    "SubchartInfo",
    "discover_subcharts",
    "load_subchart_values",
]


def _dependency_entries(charts_dir: Path):
    """Helm LoadFiles skips dot/underscore dependency groups, not their .prov files.

    Filter only value/discovery scopes. Raw snapshot bytes must remain available
    because the parent's .Files can still access provenance files in such groups.
    """
    entries = directory_entries(charts_dir, missing_ok=True)
    if entries is None:
        return None
    return [(p, d) for p, d in entries if not p.name.startswith((".", "_"))]


def _load_yaml_file(path: Path) -> dict[str, Any]:
    """Load bounded YAML, retaining the legacy empty result for a missing file."""
    return load_values_file(path, missing_ok=True)[0]


def _get_dependencies(chart_dir: Path) -> list[dict[str, Any]]:
    """Return the list of dependencies from Chart.yaml."""
    chart_yaml = chart_dir / "Chart.yaml"
    with open_local(chart_dir, directory=True):
        pass
    if not chart_yaml.exists() and not chart_yaml.is_symlink():
        return []
    data = _load_yaml_file(chart_yaml)
    deps = data.get("dependencies", [])
    return deps if isinstance(deps, list) else []


def _validate_dependencies_metadata(chart_dir: Path) -> list[dict[str, Any]] | None:
    """Load and validate dependencies from Chart.yaml; None if it has no such list.

    Raises ChartError if Chart.yaml is malformed or has duplicate aliases.
    """
    chart_yaml = chart_dir / "Chart.yaml"
    with open_local(chart_dir, directory=True):
        pass
    if not chart_yaml.exists() and not chart_yaml.is_symlink():
        return None

    try:
        data = load_values_file(chart_yaml)[0]
    except ValueTraceError as exc:
        raise ChartError(f"Malformed Chart.yaml in {chart_dir}") from exc

    # Charts with apiVersion v1 keep their dependencies in requirements.yaml. Helm
    # still reads that file for v2 charts, and it replaces the Chart.yaml list.
    requirements = chart_dir / "requirements.yaml"
    if requirements.exists() or requirements.is_symlink():
        try:
            data = {**data, **load_values_file(requirements)[0]}
        except ValueTraceError as exc:
            raise ChartError(f"Malformed requirements.yaml in {chart_dir}") from exc

    deps = data.get("dependencies")
    if deps is None:
        return None
    if not isinstance(deps, list):
        raise ChartError(f"Malformed Chart.yaml in {chart_dir}: 'dependencies' must be a list")

    where = f"{chart_dir}/Chart.yaml"
    seen_aliases: set[str] = set()
    for dep in deps:
        if not isinstance(dep, dict):
            raise ChartError(f"Malformed dependency entry in {where}: expected mapping")
        name = dep.get("name")
        if not name or not isinstance(name, str):
            raise ChartError(f"Malformed dependency in {where}: missing 'name'")
        alias = dep.get("alias") or name
        if not isinstance(alias, str):
            raise ChartError(f"Malformed dependency alias in {where}: must be string")
        if alias in seen_aliases:
            raise ChartError(f"More than one dependency with name or alias {alias!r}")
        seen_aliases.add(alias)
        if not isinstance(dep.get("condition") or "", str):
            raise ChartError(f"Malformed condition for dependency {name!r} in {where}")
        tags, imports = dep.get("tags") or [], dep.get("import-values") or []
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise ChartError(f"Malformed tags for dependency {name!r} in {where}: expected a list")
        if not isinstance(imports, list):
            raise ChartError(
                f"Malformed import-values for dependency {name!r} in {where}: expected a list"
            )

    return deps


def select_enabled_subcharts(
    subcharts: list[SubchartInfo], values: dict[str, Any]
) -> list[SubchartInfo]:
    """Evaluate top-level conditions on the fully coalesced preliminary values.

    Missing paths leave dependencies enabled, as in Helm. Non-boolean values
    are rejected rather than guessing. Disabled defaults must be removed by
    tracing again, retaining any parent/user values at the dependency path.
    """
    disabled: list[PathKey] = []
    for sc in subcharts:
        if not sc.condition:
            continue
        value: Any = values
        for segment in sc.condition.split("."):
            if not isinstance(value, dict) or segment not in value:
                break
            value = value[segment]
        else:
            if not isinstance(value, bool):
                raise ChartError(
                    f"Unsupported non-boolean dependency condition at {sc.condition}; "
                    "use a boolean value"
                )
            if not value:
                disabled.append(sc.path_prefix)
    return [
        sc
        for sc in subcharts
        if not any(sc.path_prefix[: len(prefix)] == prefix for prefix in disabled)
    ]


def _vendored_charts(chart_dir: Path, unpack_to: Path | None) -> list[tuple[str, Path]]:
    """List (path shown to the user, directory) for every chart in ``charts/``.

    ``helm dependency update`` leaves ``charts/name-1.2.3.tgz`` files; they are
    unpacked into *unpack_to*, and reported under the archive's own name.
    """
    found = []
    for item, is_directory in _dependency_entries(chart_dir / "charts") or []:
        if is_directory:
            found.append((item.name, item))
        elif item.name.endswith(".tgz"):
            if unpack_to is None:
                raise ChartError("Packaged dependencies in charts/ are unsupported here")
            from .parsers.chart_loader import unpack_chart_archive

            if len(directory_entries(unpack_to) or []) >= MAX_PACKAGES:
                raise ChartError(f"More than {MAX_PACKAGES} packaged dependencies")
            directory = unpack_chart_archive(item, Path(tempfile.mkdtemp(dir=unpack_to)))
            found.append((f"{item.name}/{directory.name}", directory))
        elif item.name.endswith(".tar.gz"):
            raise ChartError(
                f"charts/{item.name}: Helm only reads packaged dependencies ending in .tgz. "
                "Rename the file or run: helm dependency update"
            )
    return found


def discover_subcharts(
    chart_dir: Path,
    base_prefix: PathKey = (),
    displayed_chart: Path | None = None,
    ancestors: tuple[Path, ...] = (),
    *,
    unpack_to: Path | None = None,
    selecting: bool = True,
) -> list[SubchartInfo]:
    """Discover every subchart below ``chart_dir/charts``, nested ones included.

    One entry is returned per name the parent uses, so a chart imported under two
    aliases appears twice. Deeper charts come first, because their defaults are the
    weakest. Nothing is switched off here: conditions and tags depend on values.

    Packaged dependencies are unpacked below *unpack_to*, which the caller must keep
    for as long as it uses the returned ``chart_dir`` paths; without it they are refused.
    *selecting* is internal: below a chart without a dependency list, Helm ignores
    the aliases and conditions of deeper charts too.
    """
    ancestors = (*ancestors, chart_dir.resolve())
    if len(base_prefix) >= 32:
        raise ChartError("Subchart depth limit exceeded")

    declarations = _validate_dependencies_metadata(chart_dir)
    selecting = selecting and declarations is not None
    deps = declarations or []
    charts: list[tuple[str, Path, str, str]] = []
    for relative, directory in _vendored_charts(chart_dir, unpack_to):
        if not (directory / "Chart.yaml").exists():
            if any(dep["name"] == directory.name for dep in deps):
                raise ChartError(
                    "Chart dependency declared in Chart.yaml, "
                    f"but missing Chart.yaml: {directory.name}"
                )
            continue
        if directory.resolve() in ancestors:
            raise ChartError("Recursive subchart directory is unsupported")

        try:
            meta = load_values_file(directory / "Chart.yaml")[0]
        except ValueTraceError as exc:
            raise ChartError(f"Malformed Chart.yaml in subchart {relative}") from exc
        if not all(isinstance(meta.get(k), str) and meta[k] for k in ("name", "apiVersion")):
            raise ChartError(f"Malformed Chart.yaml in subchart {relative}: missing required field")
        charts.append((relative, directory, meta["name"], str(meta.get("version", ""))))

    for dep in sorted(deps, key=lambda dep: dep["name"]):
        if not any(name == dep["name"] for _, _, name, _ in charts):
            raise ChartError(
                "Chart dependency declared in Chart.yaml, but missing in charts/ directory: "
                f"{dep['name']}. Run: helm dependency update {displayed_chart or chart_dir}"
            )

    # Which chart answers to which name: declared entries first, as Helm does.
    uses: list[tuple[int, str]] = []
    for dep in deps if selecting else ():
        for position, (_, _, name, version) in enumerate(charts):
            if name == dep["name"] and version_matches(str(dep.get("version") or ""), version):
                uses.append((position, dep.get("alias") or name))
                break
    declared = {position for position, _ in uses}
    uses += [(i, chart[2]) for i, chart in enumerate(charts) if i not in declared]
    names = [effective for _, effective in uses]
    for name in names:
        if names.count(name) > 1:
            raise ChartError(
                f"charts/ holds more than one chart named {name!r}, and Helm picks one "
                "unpredictably. Run: helm dependency update"
            )

    subcharts: list[SubchartInfo] = []
    for position, effective in sorted(uses, key=lambda use: use[0]):
        relative, directory, name, version = charts[position]
        shown_chart = (
            displayed_chart / "charts" / relative
            if displayed_chart and not displayed_chart.is_file()
            else None
        )
        source_label = str((shown_chart or Path("charts") / relative) / "values.yaml")
        try:
            values, lines, cols = load_values_file(
                directory / "values.yaml", missing_ok=True, display_path=source_label
            )
        except ValueTraceError as exc:
            raise ChartError(f"Malformed values.yaml in subchart {relative}: {exc}") from exc
        path_prefix = (*base_prefix, effective)
        subcharts += discover_subcharts(
            directory, path_prefix, shown_chart, ancestors, unpack_to=unpack_to, selecting=selecting
        )
        index, entry = next(
            (
                (i, dep)
                for i, dep in enumerate(deps)
                if ((selecting and dep.get("alias")) or dep["name"]) == effective
            ),
            (len(deps), {}),
        )
        subcharts.append(
            SubchartInfo(
                name=name,
                alias=effective,
                path_prefix=path_prefix,
                chart_dir=directory,
                values=values,
                lines=lines,
                cols=cols,
                source_label=source_label,
                condition=entry.get("condition") or "",
                version=version,
                parent_declarations=declarations if selecting else None,
                imports=tuple(import_paths(entry)),
                index=index,
            )
        )
        if len(subcharts) > 512:
            raise ChartError("Subchart count limit exceeded")
    return subcharts


def load_subchart_values(
    parent_chart_dir: Path,
    parent_values: dict[str, Any],
) -> dict[str, tuple[dict[str, Any], str]]:
    """Load and merge subchart values following Helm's coalescing semantics.

    Preserved for backward compatibility with existing tests and CLI.
    """
    charts_dir = parent_chart_dir / "charts"
    checked_entries = _dependency_entries(charts_dir)
    if checked_entries is None:
        return {}

    dependencies = _get_dependencies(parent_chart_dir)
    alias_map: dict[str, str] = {}
    for dep in dependencies:
        if isinstance(dep, dict):
            name = dep.get("name", "")
            alias = dep.get("alias", name)
            alias_map[name] = alias

    global_values = parent_values.get("global", {}) or {}
    result: dict[str, tuple[dict[str, Any], str]] = {}

    for subchart_dir, is_directory in checked_entries:
        if not is_directory:
            continue
        with open_local(subchart_dir / "Chart.yaml", missing_ok=True) as metadata_fd:
            if metadata_fd is None:
                continue

        subchart_name = subchart_dir.name
        effective_name = alias_map.get(subchart_name, subchart_name)

        subchart_values = _load_yaml_file(subchart_dir / "values.yaml")
        parent_override = parent_values.get(effective_name, {}) or {}

        merged = _merge_subchart_values(subchart_values, parent_override, global_values)
        source_label = f"charts/{subchart_name}/values.yaml"
        result[effective_name] = (merged, source_label)

    return result


def _merge_subchart_values(
    subchart_defaults: dict[str, Any],
    parent_override: dict[str, Any],
    global_values: dict[str, Any],
) -> dict[str, Any]:
    """Merge subchart values following Helm coalescing order."""
    merged = copy.deepcopy(subchart_defaults)
    _deep_merge(merged, parent_override)
    if global_values:
        merged.setdefault("global", {})
        _deep_merge(merged["global"], global_values)
    return merged


def _deep_merge(target: dict[str, Any], source: dict[str, Any]) -> None:
    """In-place deep merge: source wins over target for scalar/list values."""
    for key, value in source.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _deep_merge(target[key], value)
        else:
            target[key] = copy.deepcopy(value)


# The audited opt-in slice is metadata/shape validation and orchestration of the
# existing trace_values resolver. It does not implement another coalescer.
_EXACT_VERSION = r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
LOCAL_DEPENDENCY_HINTS = {
    "LOCAL_DEPENDENCY_MODE_REQUIRED": "Use --local-dependencies with impact or diagnose for "
    "the validated local subset, or render-check for rendering-only inspection.",
    "LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED": "Use unpacked v2 application charts with matching "
    "directory/chart names; use render-check for broader rendering-only inspection.",
    "LOCAL_DEPENDENCY_MISSING": "A declared local chart is missing or incomplete; provide a "
    "complete vendored snapshot. No dependencies are downloaded.",
    "LOCAL_DEPENDENCY_VERSION_UNSUPPORTED": "Pin each declaration to the exact local chart "
    "version; version ranges and mismatches are outside this slice.",
    "LOCAL_DEPENDENCY_TAGS_UNSUPPORTED": "Dependency tags are outside this slice; inspect "
    "their rendering with render-check instead.",
    "LOCAL_DEPENDENCY_IMPORT_VALUES_UNSUPPORTED": "import-values is outside this slice; use "
    "render-check rather than trusting approximate imported provenance.",
    "LOCAL_DEPENDENCY_NESTED_UNSUPPORTED": "Nested dependencies are outside this one-level "
    "slice; use render-check for rendering-only inspection.",
    "LOCAL_DEPENDENCY_LIBRARY_UNSUPPORTED": "Library dependencies are outside this slice; "
    "use render-check for rendering-only inspection.",
    "LOCAL_DEPENDENCY_GLOBALS_UNSUPPORTED": "Globals must be flat mappings of non-null "
    "scalars; nested/global container transitions require render-check.",
    "LOCAL_DEPENDENCY_VALUES_UNSUPPORTED": "Child scopes must stay mappings with consistent "
    "container shapes and no nulls; use render-check for excluded transitions.",
    "LOCAL_DEPENDENCY_CONDITION_UNSUPPORTED": "Use one simple Boolean condition path per "
    "dependency; missing conditions leave the chart enabled.",
    "LOCAL_DEPENDENCY_LIMIT": "At most 16 logical dependencies and the bounded shared values "
    "budget are supported; reduce the investigation scope.",
}


class LocalDependencyError(ChartError):
    def __init__(self, code):
        self.code = (
            code if code in LOCAL_DEPENDENCY_HINTS else "LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED"
        )
        super().__init__(self.code + ": " + LOCAL_DEPENDENCY_HINTS[self.code])


def discover_local_subcharts(chart: Path, displayed_chart: Path) -> list[SubchartInfo]:
    """Validate one-level unpacked application charts in an already secure snapshot."""
    try:
        metadata = load_values_file(chart / "Chart.yaml")[0]
        if (
            metadata.get("apiVersion") != "v2"
            or metadata.get("type", "application") != "application"
            or not isinstance(metadata.get("name"), str)
            or not metadata.get("name")
        ):
            raise LocalDependencyError("LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED")
        if not isinstance(metadata.get("version"), str) or not re.fullmatch(
            _EXACT_VERSION, metadata["version"]
        ):
            raise LocalDependencyError("LOCAL_DEPENDENCY_VERSION_UNSUPPORTED")
        if (chart / "requirements.yaml").exists():
            raise LocalDependencyError("LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED")
        deps = metadata.get("dependencies", [])
        if not isinstance(deps, list):
            raise LocalDependencyError("LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED")
        entries = _dependency_entries(chart / "charts") or []
        physical = {p.name: p for p, is_dir in entries if is_dir}
        if len(deps) > 16 or len(physical) > 16:
            raise LocalDependencyError("LOCAL_DEPENDENCY_LIMIT")
        logical_names = set()
        for dep in deps:
            if not isinstance(dep, dict):
                raise LocalDependencyError("LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED")
            name, alias = dep.get("name"), dep.get("alias", dep.get("name"))
            if (
                any(
                    not isinstance(v, str) or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,62}", v)
                    for v in (name, alias)
                )
                or alias in logical_names
                or alias == "global"
            ):
                raise LocalDependencyError("LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED")
            logical_names.add(alias)
            if "tags" in dep:
                raise LocalDependencyError("LOCAL_DEPENDENCY_TAGS_UNSUPPORTED")
            if "import-values" in dep:
                raise LocalDependencyError("LOCAL_DEPENDENCY_IMPORT_VALUES_UNSUPPORTED")
            if set(dep) - {
                "name",
                "alias",
                "version",
                "repository",
                "condition",
                "tags",
                "import-values",
            }:
                raise LocalDependencyError("LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED")
            condition = dep.get("condition", "")
            if not isinstance(condition, str) or (
                condition
                and not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){0,31}", condition)
            ):
                raise LocalDependencyError("LOCAL_DEPENDENCY_CONDITION_UNSUPPORTED")
            if name not in physical or not (physical[name] / "Chart.yaml").is_file():
                raise LocalDependencyError("LOCAL_DEPENDENCY_MISSING")
            child = load_values_file(physical[name] / "Chart.yaml")[0]
            version = dep.get("version")
            if (
                not isinstance(version, str)
                or not re.fullmatch(_EXACT_VERSION, version)
                or version != child.get("version")
            ):
                raise LocalDependencyError("LOCAL_DEPENDENCY_VERSION_UNSUPPORTED")
        for name, path in physical.items():
            if not (path / "Chart.yaml").is_file():
                raise LocalDependencyError("LOCAL_DEPENDENCY_MISSING")
            child = load_values_file(path / "Chart.yaml")[0]
            if child.get("type", "application") != "application":
                raise LocalDependencyError("LOCAL_DEPENDENCY_LIBRARY_UNSUPPORTED")
            if child.get("apiVersion") != "v2" or child.get("name") != name:
                raise LocalDependencyError("LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED")
            if not isinstance(child.get("version"), str) or not re.fullmatch(
                _EXACT_VERSION, child["version"]
            ):
                raise LocalDependencyError("LOCAL_DEPENDENCY_VERSION_UNSUPPORTED")
            if name == "global" or (path / "requirements.yaml").exists():
                raise LocalDependencyError("LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED")
            if (
                ("dependencies" in child and not isinstance(child["dependencies"], list))
                or child.get("dependencies")
                or directory_entries(path / "charts", missing_ok=True)
            ):
                raise LocalDependencyError("LOCAL_DEPENDENCY_NESTED_UNSUPPORTED")
        found = discover_subcharts(chart, displayed_chart=displayed_chart)
        if len(found) > 16:
            raise LocalDependencyError("LOCAL_DEPENDENCY_LIMIT")
        if len({sc.alias for sc in found}) != len(found):
            raise LocalDependencyError("LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED")
        return found
    except LocalDependencyError:
        raise
    except (ValueTraceError, OSError, TypeError, KeyError):
        raise LocalDependencyError("LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED") from None


def trace_local_values(chart: Path, displayed_chart: Path, options: dict):
    """Resolve via trace_values, retaining physical provenance per logical alias.

    Callers capture chart/files through InputSnapshot before calling this helper.
    Shape restrictions avoid unverified child-null/container coalescing semantics.
    """
    from .core import _set_nested, trace_values
    from .impact.controlled import ValueBudget
    from .impact.graph import ImpactFailure

    subcharts = discover_local_subcharts(chart, displayed_chart)
    shapes: dict[tuple[Any, ...], str] = {}
    budget = ValueBudget()

    def inspect(value, prefix):
        if value is None:
            raise LocalDependencyError("LOCAL_DEPENDENCY_VALUES_UNSUPPORTED")
        kind = (
            "mapping"
            if isinstance(value, dict)
            else "list"
            if isinstance(value, list)
            else "scalar"
        )
        if prefix in shapes and shapes[prefix] != kind:
            raise LocalDependencyError("LOCAL_DEPENDENCY_VALUES_UNSUPPORTED")
        shapes[prefix] = kind
        if isinstance(value, dict):
            for key, child in value.items():
                inspect(child, (*prefix, key))
        elif isinstance(value, list):
            # Lists are atomic, but excluded nulls must not hide inside them.
            def check_nulls(item):
                if item is None:
                    raise LocalDependencyError("LOCAL_DEPENDENCY_VALUES_UNSUPPORTED")
                if isinstance(item, (dict, list)):
                    for child in item.values() if isinstance(item, dict) else item:
                        check_nulls(child)

            check_nulls(value)

    def globals_scope(value):
        if "global" in value and (
            not isinstance(value["global"], dict)
            or any(v is None or isinstance(v, (dict, list)) for v in value["global"].values())
        ):
            raise LocalDependencyError("LOCAL_DEPENDENCY_GLOBALS_UNSUPPORTED")

    try:
        for sc in subcharts:
            budget.charge(sc.values)
            globals_scope(sc.values)
            inspect(sc.values, sc.path_prefix)
        layers = [options["default_values"], *[o[0] for o in options["overrides"]]]
        for entry in options.get("extra_set_entries") or ():
            if subcharts and any(type(part) is int for part in entry.path):
                raise LocalDependencyError("LOCAL_DEPENDENCY_VALUES_UNSUPPORTED")
            layer: dict[str, Any] = {}
            _set_nested(layer, entry.path, entry.value)
            layers.append(layer)
        for layer in layers:
            budget.charge(layer)
            if subcharts:
                globals_scope(layer)
            for sc in subcharts:
                if sc.alias in layer:
                    value = layer[sc.alias]
                    if not isinstance(value, dict):
                        raise LocalDependencyError("LOCAL_DEPENDENCY_VALUES_UNSUPPORTED")
                    globals_scope(value)
                    inspect(value, sc.path_prefix)
        result = trace_values(**dict(options, subcharts=subcharts, process_dependencies=False))
        budget.charge(result.values)
        try:
            enabled = select_enabled_subcharts(subcharts, result.values)
        except ChartError:
            raise LocalDependencyError("LOCAL_DEPENDENCY_CONDITION_UNSUPPORTED") from None
        if len(enabled) != len(subcharts):
            result = trace_values(**dict(options, subcharts=enabled, process_dependencies=False))
            budget.charge(result.values)
        return result, enabled, len(subcharts)
    except ImpactFailure:
        raise LocalDependencyError("LOCAL_DEPENDENCY_LIMIT") from None
