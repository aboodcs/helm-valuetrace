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
