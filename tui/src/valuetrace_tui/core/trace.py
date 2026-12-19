"""Provenance for one value, taken verbatim from the engine's explain output.

``TraceDoc`` is built by calling the engine's own ``format_explain`` in JSON mode
(exactly what ``helm valuetrace --explain KEY -o json`` prints) so the TUI can
never show provenance the engine did not produce. The ladder groups the engine's
recorded events by layer in precedence order; a layer without events is shown as
"not set", which is provable from the absence of events.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .engine_api import PathKey


@dataclass(frozen=True)
class TraceEvent:
    key: str  # dotted path the event was recorded at (may be a parent/child path)
    path: PathKey
    source: str  # display location, e.g. "staging.yaml:5" or "--set[1]"
    source_type: str
    file: str  # engine source label (identifies the layer)
    line: int | None
    column: int | None
    status: str  # "contributing" | "overridden" (engine-assigned)
    value: Any  # already redacted by the engine redactor we supplied


@dataclass(frozen=True)
class TraceDoc:
    key: str
    path: PathKey
    present: bool
    final_value: Any
    final_source: str | None
    contributors: tuple[dict[str, Any], ...]
    generated: bool
    events: tuple[TraceEvent, ...]
    reason: str

    @property
    def winners(self) -> tuple[TraceEvent, ...]:
        return tuple(e for e in self.events if e.status == "contributing")

    @property
    def replaced_value(self) -> TraceEvent | None:
        """The most recent overridden event recorded before the first winner."""
        last: TraceEvent | None = None
        for event in self.events:
            if event.status == "contributing":
                break
            last = event
        return last


def doc_from_explain_json(text: str, path: PathKey) -> TraceDoc:
    raw = json.loads(text)
    events = tuple(
        TraceEvent(
            key=item["key"],
            path=tuple(item["path"]),
            source=item["source"],
            source_type=item["source_type"],
            file=item["file"],
            line=item["line"],
            column=item["column"],
            status=item["status"],
            value=item["value"],
        )
        for item in raw["history"]
    )
    return TraceDoc(
        key=raw["key"],
        path=path,
        present=raw["present"],
        final_value=raw["final_value"],
        final_source=raw["final_source"],
        contributors=tuple(raw["contributors"]),
        generated=raw["generated"],
        events=events,
        reason=raw["reason"],
    )


@dataclass
class LadderRow:
    """One row of the precedence ladder: a layer and what it did to the key."""

    layer_index: int  # position in precedence order (0 = lowest)
    layer_label: str
    layer_display: str
    layer_kind: str
    event: TraceEvent | None  # None => this layer did not assign the key
    wins: bool = False
    exact: bool = True  # False when the event was recorded at a parent/child path


@dataclass
class Ladder:
    rows: list[LadderRow] = field(default_factory=list)
    unmatched: list[TraceEvent] = field(default_factory=list)


def build_ladder(doc: TraceDoc, layers: list[Any]) -> Ladder:
    """Arrange the engine's events by layer, in precedence order.

    ``layers`` are ``analysis.Layer`` objects (label/display/kind in order).
    Events whose source label matches no known layer are reported in
    ``unmatched`` rather than dropped.
    """
    by_label: dict[str, list[TraceEvent]] = {}
    known = {layer.label for layer in layers}
    ladder = Ladder()
    for event in doc.events:
        if event.file in known:
            by_label.setdefault(event.file, []).append(event)
        else:
            ladder.unmatched.append(event)
    for index, layer in enumerate(layers):
        events = by_label.get(layer.label, [])
        if not events:
            ladder.rows.append(LadderRow(index, layer.label, layer.display, layer.kind, None))
            continue
        for event in events:
            ladder.rows.append(
                LadderRow(
                    index,
                    layer.label,
                    layer.display,
                    layer.kind,
                    event,
                    wins=event.status == "contributing",
                    exact=event.path == doc.path,
                )
            )
    return ladder
