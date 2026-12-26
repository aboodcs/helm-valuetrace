"""Single source of truth for the views, their keys and the bottom bar.

A key means the same thing in every view. The help view, the bottom bar and
docs/FEATURES.md are all made from these tables.
"""

from __future__ import annotations

# The six views, in tab order. Compare is opened with :compare only.
AREAS = ("values", "unused", "problems", "sources", "history", "help")
AREA_TITLES = {
    "values": "Values",
    "unused": "Unused",
    "problems": "Problems",
    "sources": "Sources",
    "history": "History",
    "help": "Help",
    "compare": "Compare",
}
AREA_ABOUT = {
    "values": "Every final value. The right side shows which file and line set it.",
    "unused": "Values that change nothing in the rendered chart. Yours are listed first.",
    "problems": "Schema errors, unknown keys, type changes and YAML traps.",
    "sources": "Every file and option that gives values. A later one wins.",
    "history": "Which Git commits changed a final value, who made them, and why it changed.",
    "compare": "This setup next to another one, for example the chart defaults.",
    "help": "Keys, commands and words.",
}

GLOBAL = [
    ("1 - 6", "Switch view"),
    ("Tab", "Move between the list and the details"),
    ("/", "Filter the list (in a file: find text)"),
    ("Enter", "Open the file at the line that set the value"),
    ("h", "Show which Git commits changed the selected value"),
    ("Esc", "Go back or clear the filter; twice at the start: choose other files"),
    (":", "Type a command or any value name"),
    ("?", "Help"),
    ("q", "Quit"),
]

VIEW_KEYS: dict[str, list[tuple[str, str]]] = {
    "values": [
        ("f", "Show all, changed, added, secret, or only values with problems"),
        ("t", "Switch between the flat list and a tree"),
        ("Right / Left", "In the tree: open or close a branch"),
        ("*", "In the tree: open everything below"),
        ("c", "In the tree: close everything"),
    ],
    "problems": [("i", "Show or hide notes")],
    "sources": [("Enter", "On a source: go into the file. On a line: show that value")],
    "history": [
        ("Enter", "On a commit: go to its values. On a value: show it as it is now"),
    ],
    "compare": [
        ("b", "Choose what to compare with"),
        ("u", "Show or hide unchanged values"),
    ],
    "project": [
        ("Tab", "Move between path, charts found near you, recent charts and folders"),
        ("Enter", "Use the typed or selected folder"),
        ("Backspace", "In the folder list: go up"),
    ],
    "config": [
        ("Tab", "Move between the file list, your selection and the add field"),
        ("Enter / a", "In the file list: add the file"),
        ("d or Delete", "Remove the selected entry"),
        ("K / J  or  Shift+Up / Shift+Down", "Move the selected file earlier or later"),
        ("Ctrl+R", "Analyze"),
        ("Esc", "Back to choosing a chart"),
    ],
}

COMMANDS: list[tuple[str, str]] = [
    (":values", "every value"),
    (":unused", "values that change nothing"),
    (":problems", "errors and warnings"),
    (":sources", "files in order"),
    (":compare", "this setup next to another"),
    (":value NAME", "which files set one value"),
    (":history NAME", "which commits changed it"),
    (":tour", "the short introduction"),
    (":help", "all keys"),
    (":q", "quit"),
]

# Typed command -> what it opens. The old names keep working.
ALIASES: dict[str, str] = {
    **dict.fromkeys(("values", "val", "v"), "values"),
    **dict.fromkeys(("unused", "un"), "unused"),
    **dict.fromkeys(("problems", "diagnostics", "diag", "dg"), "problems"),
    **dict.fromkeys(
        ("sources", "source", "src", "files", "summary", "overview", "ov", "o"), "sources"
    ),
    **dict.fromkeys(("subcharts", "deps", "dependencies", "dp"), "sources"),
    **dict.fromkeys(("compare", "diff", "df"), "compare"),
    **dict.fromkeys(("value", "trace", "tr", "t"), "value"),
    **dict.fromkeys(("history", "hist", "git", "log"), "history"),
    **dict.fromkeys(("help", "h", "?"), "help"),
    "tour": "tour",
    **dict.fromkeys(("q", "quit", "exit"), "quit"),
}

# What each word and color means; shown in Help.
WORDS: list[tuple[str, str, str]] = [
    ("default", "dim", "nobody changed the chart's own value"),
    ("changed", "", "a later file or --set replaced it"),
    ("added", "", "not in the chart's defaults; check the spelling"),
    ("secret", "", "hidden, because the name looks sensitive"),
    ("unused", "dim", "no rendered field changed when this value changed"),
    ("not sure", "dim", "not seen, but some on/off switches could not be tested"),
    ("warning", "yellow", "works, but is probably not what you want"),
    ("error", "bold red", "Helm or your rules refuse it"),
]

# The bottom bar. The tabs above already show the keys 1 to 6.
_BAR = [("/", "filter"), ("enter", "open file"), ("tab", "details")]
_BAR_END = [("?", "help"), ("esc", "back"), ("q", "quit")]
BAR: dict[str, list[tuple[str, str]]] = {
    "values": [*_BAR, ("h", "history"), ("f", "state"), *_BAR_END],
    "unused": [*_BAR, *_BAR_END],
    "problems": [*_BAR, ("i", "notes"), *_BAR_END],
    "sources": [("/", "find"), ("enter", "open"), ("tab", "details"), *_BAR_END],
    "history": [("/", "filter"), ("enter", "values"), ("tab", "details"), *_BAR_END],
    "compare": [*_BAR, ("b", "choose"), ("u", "all"), *_BAR_END],
    "help": [("tab", "details"), ("esc", "back"), ("q", "quit")],
}

FOOTER: dict[str, str] = {
    "project": "Enter open  Tab next field  Backspace parent  ? help  Ctrl+Q quit",
    "config": "Enter add file   d remove   K/J move up/down   Ctrl+R analyze   Esc back   ? help",
}
