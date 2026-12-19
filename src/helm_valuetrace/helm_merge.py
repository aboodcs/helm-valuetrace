"""Compute a chart's ``.Values`` in the same order of operations as Helm.

Helm resolves values in three steps, and each one is visible in the result:

1. dependencies are selected (version range, alias, then tags, then conditions);
2. every chart that declares dependencies absorbs its children's values, plus
   anything it lists under ``import-values``;
3. user values are laid over the chart tree, parents over children, and the
   parent's ``global`` is pushed down into every child.

The null rules differ between these steps and between Helm 3 and Helm 4, so the
steps are kept separate instead of being folded into one generic deep merge.
Behaviour is checked against real ``helm template`` (3.21.4 and 4.3.0) in
``tests/test_helm_dependency_oracle.py``.

Every value also carries where it was written through the final merge, so the
reported origin is the one that really won and not a reconstruction afterwards.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, NamedTuple

from .exceptions import ValueTraceError

if TYPE_CHECKING:
    from .models import PathKey, SubchartInfo

__all__ = ["ChartNode", "import_paths", "resolve_values", "version_matches"]

Values = dict[str, Any]


class Located(NamedTuple):
    """A value that is not a table, together with the place it was written.

    ``home`` is its path in the merged tree before ``global`` or ``import-values``
    moved it; ``source`` labels the chart's values file, or None for user input.
    """

    value: Any
    home: PathKey
    source: str | None


def _locate(values: Values, prefix: PathKey, source: str | None) -> Values:
    return {
        key: _locate(child, (*prefix, key), source)
        if isinstance(child, dict)
        else Located(child, (*prefix, key), source)
        for key, child in values.items()
    }


def _is_null(value: Any) -> bool:
    return value is None or (isinstance(value, Located) and value.value is None)


@dataclass
class ChartNode:
    """One chart in the dependency tree, under the name its parent uses for it."""

    name: str
    values: Values
    version: str = ""
    source: str = ""
    info: SubchartInfo | None = None
    # None (no list in Chart.yaml) and an empty list are different cases for Helm.
    declarations: list[dict[str, Any]] | None = None
    children: list[ChartNode] = field(default_factory=list)


# --------------------------------------------------------------------------
# Version ranges (the subset of syntax Chart.yaml accepts)
# --------------------------------------------------------------------------
_VERSION = re.compile(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?")
_WILD = r"(?:\d+|[xX*])"
_TERM = re.compile(
    rf"\s*(=>|>=|<=|=<|!=|~>|[=<>~^])?\s*v?({_WILD})(?:\.({_WILD}))?(?:\.({_WILD}))?"
    r"(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?\s*(?:,|\s|$)"
)
_HYPHEN = re.compile(r"\s*(\S+)\s+-\s+(\S+)\s*")


def _order(numbers: tuple[int, int, int], pre: str | None) -> tuple:
    """Semantic-version sort key; a release sorts after all its pre-releases."""
    if not pre:
        return (numbers, 1, ())
    parts = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split("."))
    return (numbers, 0, parts)


def _term_matches(version: re.Match[str], term: re.Match[str]) -> bool:
    operator, *raw, pre = term.groups()
    wild = [part is None or part in "xX*" for part in raw]
    wild[1] = wild[0] or wild[1]
    wild[2] = wild[1] or wild[2]
    want = tuple(0 if loose else int(part) for part, loose in zip(raw, wild, strict=True))
    have = tuple(int(part or 0) for part in version.groups()[:3])
    if version.group(4) and not pre:
        return False  # pre-releases must be asked for explicitly
    have_key, want_key = _order(have, version.group(4)), _order(want, pre)  # type: ignore[arg-type]
    same_major, same_minor = have[0] == want[0], have[:2] == want[:2]
    within_tilde = wild[0] or (same_major and (wild[1] or same_minor))

    if operator in (None, "="):
        return within_tilde if wild[2] else have_key == want_key
    if operator == "!=":
        return not within_tilde if wild[2] else have_key != want_key
    if operator == ">":
        if not wild[2]:
            return have_key > want_key
        return have[0] > want[0] or (same_major and not wild[1] and have[1] > want[1])
    if operator == "<":
        return have_key < want_key
    if operator in (">=", "=>"):
        return have_key >= want_key
    if operator in ("<=", "=<"):
        return have_key <= want_key or (wild[2] and within_tilde)
    if have_key < want_key:
        return False
    if operator in ("~", "~>"):
        return within_tilde or (want == (0, 0, 0) and not pre)
    if wild[0] or wild[1] or want[0]:
        return wild[0] or same_major
    if want[1] or wild[2]:
        return same_minor
    return have == want


def version_matches(constraint: str, version: str) -> bool:
    """Whether a dependency's ``version`` range accepts a vendored chart version."""
    parsed = _VERSION.fullmatch(version)
    if parsed is None or not constraint:
        return False  # Helm: a missing version matches nothing
    accepted = False
    for alternative in constraint.split("||"):
        hyphen = _HYPHEN.fullmatch(alternative)
        text = f">={hyphen[1]}, <={hyphen[2]}" if hyphen else alternative
        position, terms = 0, []
        text = text.strip() or "*"
        while position < len(text):
            term = _TERM.match(text, position)
            if term is None:
                return False  # Helm treats an unreadable range as "no match"
            terms.append(term)
            position = term.end()
        accepted = accepted or all(_term_matches(parsed, term) for term in terms)
    return accepted


# --------------------------------------------------------------------------
# Merging two tables
# --------------------------------------------------------------------------
def _copied(value: Any) -> Any:
    """Copy a value tree so that no two places share a table.

    ``copy.deepcopy`` would keep a table that occurs twice shared in the copy, and
    dropping a null in one place would then drop it in the other as well.
    """
    if isinstance(value, dict):
        return {key: _copied(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_copied(child) for child in value]
    return value


def _drop_nulls(table: Values) -> None:
    for key in list(table):
        if _is_null(table[key]):
            del table[key]
        elif isinstance(table[key], dict):
            _drop_nulls(table[key])


def _merge_tables(strong: Values, weak: Values, *, keep_nulls: bool) -> Values:
    """Fill *strong* with whatever only *weak* has; *strong* wins every conflict.

    A null in *strong* deletes the weaker value, unless nulls must survive for a
    later step (``keep_nulls``). Sub-tables are shared rather than copied, because
    Helm shares them too and overlapping ``import-values`` make that observable.
    """
    nulls = [key for key, value in strong.items() if _is_null(value)]
    for key in list(weak):
        value = weak[key]
        if key not in strong:
            strong[key] = value
        elif _is_null(strong[key]):
            if not keep_nulls and not _is_null(value):
                del strong[key]
        elif isinstance(value, dict) and isinstance(strong[key], dict):
            _merge_tables(strong[key], value, keep_nulls=keep_nulls)
    for key in nulls:
        weak[key] = strong.get(key)
    return strong


def _apply_chart_values(node: ChartNode, values: Values, *, merging: bool, helm4: bool) -> None:
    """Lay *values* over the chart's own ``values.yaml``, editing *values* in place."""
    children = {child.name for child in node.children}
    for key, default in _copied(node.values).items():
        if key not in values:
            if helm4 and not merging:
                if _is_null(default):
                    continue
                if isinstance(default, dict):
                    _drop_nulls(default)
            values[key] = default
        elif _is_null(values[key]):
            if not merging:
                del values[key]
        elif isinstance(values[key], dict) and isinstance(default, dict):
            # Nulls aimed at a child chart must reach that child's own defaults.
            keep_nulls = merging or key in children
            if helm4 and not keep_nulls:
                _drop_nulls(default)
            _merge_tables(values[key], default, keep_nulls=keep_nulls)


def _push_globals(child: Values, parent: Values) -> None:
    ours, theirs = child.get("global", {}), parent.get("global", {})
    if not isinstance(ours, dict) or not isinstance(theirs, dict):
        return
    for key, value in theirs.items():
        if isinstance(value, dict):
            table = dict(value)
            if key not in ours:
                ours[key] = table
            elif isinstance(ours[key], dict):
                ours[key] = _merge_tables(table, ours[key], keep_nulls=True)
        elif not isinstance(ours.get(key), dict):
            ours[key] = value
    child["global"] = ours


def _coalesce(node: ChartNode, values: Values, *, merging: bool, helm4: bool) -> Values:
    _apply_chart_values(node, values, merging=merging, helm4=helm4)
    for child in node.children:
        scope = values.setdefault(child.name, {})
        if not isinstance(scope, dict):
            found = scope.value if isinstance(scope, Located) else scope
            shown = "null" if found is None else type(found).__name__
            raise ValueTraceError(
                f"Values for subchart {child.name!r} must be a mapping, found {shown}. "
                f"Helm rejects this too; to turn a subchart off, use its condition "
                f"(often {child.name}.enabled=false)"
            )
        _push_globals(scope, values)
        _coalesce(child, scope, merging=merging, helm4=helm4)
    return values


# --------------------------------------------------------------------------
# Dependency selection and import-values
# --------------------------------------------------------------------------
def _table(values: Any, path: str) -> Values | None:
    for segment in path.split("."):
        values = values.get(segment) if isinstance(values, dict) else None
    return values if isinstance(values, dict) else None


def _is_enabled(declaration: dict[str, Any], values: Values, scope: str) -> bool:
    """Tags first, then conditions: the first condition that is a boolean decides."""
    tags = _table(values, "tags") or {}
    votes = [tags[t] for t in declaration.get("tags") or [] if isinstance(tags.get(t), bool)]
    enabled = any(votes) or not votes
    for condition in (declaration.get("condition") or "").strip().split(","):
        if not condition:
            continue
        *parents, last = (scope + condition).split(".")
        holder = _table(values, ".".join(parents)) if parents else values
        found = (holder or {}).get(last)
        if isinstance(found, bool):
            return found
    return enabled


def _select_dependencies(node: ChartNode, values: Values, scope: str, *, helm4: bool) -> None:
    """Apply versions, aliases, tags and conditions, dropping disabled children."""
    if node.declarations is None:
        return
    declared, children = node.declarations, node.children

    def provides(child: ChartNode, declaration: dict[str, Any]) -> bool:
        return child.name == declaration["name"] and version_matches(
            str(declaration.get("version") or ""), child.version
        )

    wanted = [dict(d) for d in declared]
    # Helm 3 edits its only copy of these entries. A chart used under two aliases
    # therefore gets its children's aliases and import-values the first time only.
    renamed = [dict(d) for d in declared] if helm4 else declared
    for entry in renamed:
        entry["name"] = entry.get("alias") or entry["name"]
    selected = [c for c in children if not any(provides(c, d) for d in wanted)]
    for declaration, entry in zip(wanted, renamed, strict=True):
        chart = next((c for c in children if provides(c, declaration)), None)
        if chart is not None:
            selected.append(replace(chart, name=entry["name"], children=list(chart.children)))
    node.children = selected
    merged = _coalesce(node, _copied(values), merging=False, helm4=helm4)
    node.declarations = [d for d in renamed if _is_enabled(d, merged, scope)] or None
    disabled = {d["name"] for d in renamed if not _is_enabled(d, merged, scope)}
    node.children = [c for c in selected if c.name not in disabled]
    for child in node.children:
        _select_dependencies(child, merged, f"{scope}{child.name}.", helm4=helm4)


def _import_child_values(node: ChartNode, *, helm4: bool) -> None:
    for child in node.children:
        _import_child_values(child, helm4=helm4)
    if node.declarations is None:
        return
    own = _coalesce(node, {}, merging=True, helm4=helm4)
    imported: Values = {}
    for declaration in node.declarations:
        for child_path, parent_path in import_paths(declaration):
            table = _table(own, f"{declaration['name']}.{child_path}")
            if table is None:
                continue
            for segment in reversed(parent_path):
                table = {segment: table}
            _merge_tables(imported, table, keep_nulls=True)
        declaration["import-values"] = []
    node.values = _merge_tables(_copied(own), imported, keep_nulls=True)


def import_paths(declaration: dict[str, Any]) -> Iterable[tuple[str, PathKey]]:
    """Yield (path inside the child, path inside the parent) per ``import-values`` item."""
    for item in declaration.get("import-values") or []:
        if isinstance(item, str):
            yield f"exports.{item}", ()
        elif isinstance(item, dict):
            # Helm prints a missing side as Go's "<nil>" and carries on.
            child, parent = (str(item.get(side, "<nil>")) for side in ("child", "parent"))
            yield child, () if parent == "." else tuple(parent.split("."))


def _build(infos: list[SubchartInfo], prefix: PathKey, *, process: bool) -> list[ChartNode]:
    nodes, seen = [], set()
    for info in infos:
        if info.path_prefix[:-1] != prefix:
            continue
        # One vendored chart may back several aliases; Helm starts from the chart.
        selecting = process and info.parent_declarations is not None
        if selecting and info.chart_dir in seen:
            continue
        seen.add(info.chart_dir)
        nodes.append(
            ChartNode(
                name=info.name if selecting else info.alias,
                values=info.values,
                version=info.version,
                source=info.source_label,
                info=info,
                declarations=_declarations(infos, info.path_prefix) if process else None,
                children=_build(infos, info.path_prefix, process=process),
            )
        )
    return nodes


def _declarations(infos: list[SubchartInfo], prefix: PathKey) -> list[dict[str, Any]] | None:
    """Copy the dependency entries of the chart at *prefix*; selection edits them."""
    for info in infos:
        if info.path_prefix[:-1] == prefix and info.parent_declarations is not None:
            return [dict(entry) for entry in info.parent_declarations]
    return None


class Resolved(NamedTuple):
    values: Values
    origins: dict[PathKey, Located]
    subcharts: list[SubchartInfo]


def resolve_values(
    chart_values: Values,
    user_values: Values,
    subcharts: Iterable[SubchartInfo] = (),
    *,
    helm4: bool,
    process_dependencies: bool = True,
    chart_source: str = "",
) -> Resolved:
    """Return the values Helm would render with, and the subcharts left enabled.

    With ``process_dependencies=False`` every subchart given is used as it is:
    callers that apply their own stricter selection rules pass the result here.
    """
    infos = list(subcharts)
    process = process_dependencies
    root = ChartNode(
        name="",
        values=chart_values,
        source=chart_source,
        declarations=_declarations(infos, ()) if process else None,
        children=_build(infos, (), process=process),
    )
    if process:
        _select_dependencies(root, user_values, "", helm4=helm4)

    enabled: list[SubchartInfo] = []
    known = {info.path_prefix: info for info in infos}
    position = {id(info): index for index, info in enumerate(infos)}

    def settle(node: ChartNode, prefix: PathKey) -> None:
        node.values = _locate(node.values, prefix, node.source)
        # Two aliases of one chart still share its children; each needs its own.
        node.children = [replace(child) for child in node.children]
        for child in sorted(node.children, key=lambda c: position[id(c.info)]):
            path = (*prefix, child.name)
            settle(child, path)
            if child.info is not None:
                found = known.get(path)
                enabled.append(found or replace(child.info, alias=child.name, path_prefix=path))

    settle(root, ())
    if process:
        _import_child_values(root, helm4=helm4)
    located = _coalesce(root, _locate(user_values, (), None), merging=False, helm4=helm4)

    origins: dict[PathKey, Located] = {}

    def split(table: Values, prefix: PathKey) -> Values:
        plain = {}
        for key, value in table.items():
            if isinstance(value, dict):
                plain[key] = split(value, (*prefix, key))
            else:
                origins[(*prefix, key)] = value
                plain[key] = _copied(value.value)
        return plain

    return Resolved(split(located, ()), origins, enabled)
