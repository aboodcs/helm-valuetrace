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


def render_diff(document: dict[str, Any], output: str) -> None:
    if output == "json":
        print(json.dumps(document, indent=2, ensure_ascii=True, allow_nan=False))
        return
    if output == "yaml":
        print(yaml.safe_dump(document, sort_keys=False, allow_unicode=False).rstrip())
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
