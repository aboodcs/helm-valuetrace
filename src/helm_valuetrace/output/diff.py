"""Render only the diff engine's safe structured document."""

from __future__ import annotations

import json
from typing import Any

import yaml

from .safety import terminal_safe


def _value(side: dict[str, Any]) -> str:
    if not side["present"]:
        return "<absent>"
    return json.dumps(side["value"], ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def _source(source: dict[str, Any] | None) -> str:
    if source is None:
        return "<none>"
    label = source["source"]
    if source["line"] is not None:
        label += ":" + str(source["line"])
    if source["column"] is not None:
        label += ":" + str(source["column"])
    return (
        label + " (" + source["source_type"] + ")" + (" [redacted]" if source["redacted"] else "")
    )


def _place(source: dict[str, Any] | None) -> str:
    """Where a value was written, short: ``prod.yaml:7``."""
    if source is None:
        return "<none>"
    if source["redacted"]:
        return "[redacted]"
    label = source["source"]
    return label + (":" + str(source["line"]) if source["line"] is not None else "")


_MARK = {"ADDED": "+", "REMOVED": "-"}


def _render_short(document: dict[str, Any]) -> None:
    """C4: two lines a key; the full record is --verbose, JSON and YAML."""
    metadata, summary = document["metadata"], document["summary"]
    majors = (metadata["before_helm_major_version"], metadata["after_helm_major_version"])
    rules = f"Helm {majors[0]}" if majors[0] == majors[1] else f"Helm {majors[0]} -> {majors[1]}"
    print(f"HELM VALUETRACE DIFF ({rules} rules)")
    width = min(max((len(e["key"]) for e in document["changes"]), default=0), 60)
    for entry in document["changes"]:
        before, after = entry["before"], entry["after"]
        changes = entry["changes"]
        mark = next((_MARK[c] for c in changes if c in _MARK), "~")
        if mark == "+":
            what = _value(after)
        elif mark == "-":
            what = _value(before)
        elif "MODIFIED" in changes:
            what = f"{_value(before)} -> {_value(after)}"
            if "TYPE_CHANGED" in changes:
                what += f"  (type: {before['value_type']} -> {after['value_type']})"
        else:
            what = f"{_value(after)}  (same value, set elsewhere)"
        print(terminal_safe(f"{mark} {entry['key'].ljust(width)}  {what}"))
        places = [_place(side["winning_source"]) for side in (before, after) if side["present"]]
        line = " -> ".join(places)
        if entry["path_redacted"]:
            line += "  (path metadata redacted)"
        print(terminal_safe(f"    {line}"))
    if not document["changes"]:
        print("No changes in the selected scope.")
    categories = summary["categories"]
    print(
        f"\n{summary['changed_paths']} changed: {categories.get('ADDED', 0)} added, "
        f"{categories.get('REMOVED', 0)} removed, {categories.get('MODIFIED', 0)} modified "
        f"({metadata['before_value_count']} values before, {metadata['after_value_count']} after)."
    )
    if not (metadata["before_provenance_complete"] and metadata["after_provenance_complete"]):
        print("Some sources could not be traced completely; see --verbose.")
    print("Use --verbose for every source and flag, or -o json.")


def render_diff(document: dict[str, Any], output: str, verbose: bool = False) -> None:
    if output == "json":
        print(json.dumps(document, indent=2, ensure_ascii=True, allow_nan=False))
        return
    if output == "yaml":
        print(yaml.safe_dump(document, sort_keys=False, allow_unicode=False).rstrip())
        return
    if not verbose:
        _render_short(document)
        return
    print("HELM VALUETRACE DIFF")
    print(
        f"Helm semantics: BEFORE={document['metadata']['before_helm_major_version']} "
        f"AFTER={document['metadata']['after_helm_major_version']}"
    )
    print("KEY | CHANGES | BEFORE (type) | AFTER (type)")
    for entry in document["changes"]:
        before, after = entry["before"], entry["after"]
        print(
            terminal_safe(
                f"{entry['key']} | {', '.join(entry['changes'])} | "
                f"{_value(before)} ({before['value_type']}) | "
                f"{_value(after)} ({after['value_type']})"
            )
        )
        for name, side in (("BEFORE", before), ("AFTER", after)):
            contributors = (
                "; ".join(_source(source) for source in side["contributing_sources"]) or "<none>"
            )
            print(
                terminal_safe(
                    f"  {name} winner: {_source(side['winning_source'])}; "
                    f"contributors: {contributors}"
                )
            )
            print(
                f"  {name} sensitive={str(side['sensitive']).lower()} "
                f"composite={str(side['composite']).lower()} "
                f"provenance_complete={str(side['provenance_complete']).lower()}"
            )
        if entry["path_redacted"]:
            print("  Path metadata redacted.")
    if not document["changes"]:
        print("No changes in the selected scope.")
    summary, metadata = document["summary"], document["metadata"]
    print(
        f"\n{summary['changed_paths']} changed paths; "
        f"{metadata['before_value_count']} before values, "
        f"{metadata['after_value_count']} after values."
    )
    print(
        "Categories: "
        + "; ".join(f"{name}={count}" for name, count in summary["categories"].items())
    )
    print(
        f"Provenance complete: BEFORE={str(metadata['before_provenance_complete']).lower()} "
        f"AFTER={str(metadata['after_provenance_complete']).lower()}; redaction enabled."
    )
