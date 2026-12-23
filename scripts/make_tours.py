#!/usr/bin/env python3
"""Make the two narrated video tours and the README GIF.

    python scripts/make_tours.py voice --model kokoro-v1.0.onnx --voices voices-v1.0.bin
    python scripts/make_tours.py video

`voice` speaks the narration with Kokoro (kokoro-onnx; run it in an environment that has it).
`video` runs every command and every key press for real, in a pseudo-terminal, on a copy of
the demo chart and the examples, and writes:

    build/tours/helm-valuetrace-cli-tour.mp4   the command line, chapter by chapter
    build/tours/helm-valuetrace-tui-tour.mp4   the terminal app, view by view
    docs/media/tui-preview.gif                 a short silent preview for the README

The two tours are not committed: attach them to the GitHub release that the README links to.
The older copies in docs/media/ stay, because the PyPI pages of older versions link to them.

It needs the two programs and Helm on PATH, plus Pillow, pyte and imageio-ffmpeg. These are
tools for making the videos, not dependencies of Helm ValueTrace. Set VALUETRACE_TOUR_CHART
to an unpacked public chart (the tours use cert-manager) to include the "real chart" steps.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MEDIA = ROOT / "docs" / "media"
TOURS_OUT = ROOT / "build" / "tours"
DEMO = ROOT / "tui" / "src" / "valuetrace_tui" / "demo" / "shop"
WORK = Path(tempfile.gettempdir()) / "valuetrace-tour"
VOICE_DIR = Path(tempfile.gettempdir()) / "valuetrace-tour-voice"
BIG_CHART = os.environ.get("VALUETRACE_TOUR_CHART", "")
VOICE, SPEED = "af_heart", 1.0
FPS = 24
DOWN, UP, RIGHT, ENTER, ESC, TAB, CTRL_R = "\x1b[B", "\x1b[A", "\x1b[C", "\r", "\x1b", "\t", "\x12"
SHIFT_TAB = "\x1b[Z"


@dataclass
class Step:
    say: str  # narration; it is also the caption
    run: str = ""  # a shell command: typed, then run for real
    cwd: str = "shop"  # folder of the command, inside the workspace
    launch: str = ""  # start the terminal app with this command line
    keys: list[str] = field(default_factory=list)  # keys for the running app
    label: str = ""  # the keys, as shown on screen
    card: tuple[str, list[str], list[str]] | None = None  # title, lines, code
    settle: float = 1.5  # seconds to wait after the last key
    big: bool = False  # needs VALUETRACE_TOUR_CHART


Chapter = tuple[str, list[Step]]

# ----- the command-line tour ------------------------------------------------------------
CLI: list[Chapter] = [
    ("Welcome", [
        Step("You run helm upgrade, and production breaks. The image tag is wrong, and nobody "
             "knows which of your values files set it. Helm shows you the final result. It never "
             "tells you where a value came from, which values it silently ignored, or which ones "
             "YAML quietly changed.",
             card=("Where did this value come from?", [
                 "Which values does my chart never use?", "What is wrong with them?"], [])),
        Step("Helm ValueTrace answers all three questions. In this video you will see its whole "
             "command line, step by step, on real charts, with real output. Nothing in this "
             "video is mocked: every command really runs.",
             card=("Helm ValueTrace", ["The command-line tour",
                                       "Local  ·  read-only  ·  no cluster needed"], [])),
    ]),
    ("Install", [
        Step("Installing takes a minute. You need Python 3.10 or newer, on Linux. Clone "
             "the repository, create a virtual environment, and install it: you get the "
             "engine and the terminal app together. Or use pipx, straight from GitHub.",
             card=("Install", ["Python 3.10+, Linux. Helm 3 or 4 for usage checks, the plugin."], [
                 "git clone https://github.com/aboodcs/helm-valuetrace.git",
                 "cd helm-valuetrace",
                 "python3 -m venv .venv && . .venv/bin/activate",
                 "pip install ."])),
        Step("Let's check it. The engine prints its version, and the terminal app confirms that "
             "it found a compatible engine. We are ready.",
             run="helm-valuetrace --version && vt --check"),
    ]),
    ("The demo chart", [
        Step("We start with the demo chart that comes with the tool: a small web shop. These are "
             "its defaults. Two replicas, the nginx image with tag 1.25, a port, an ingress that "
             "is switched off, a database password, a country, and an old flag that nothing uses "
             "any more.",
             run="cat values.yaml"),
        Step("And this is the production file. It raises the replicas to five, moves the image "
             "to 1.26, and turns the ingress on. But look closely. country: NO is meant to be "
             "Norway, yet YAML reads the word NO as the boolean false. And image is misspelled, "
             "with a double a. Helm accepts both mistakes without a single word.",
             run="cat prod.yaml"),
    ]),
    ("Where does each value come from?", [
        Step("This is the main command. Give it the chart, and the same values files you give "
             "Helm, in the same order. For every final value you get the value, the exact file "
             "and line that set it, and how many times it was assigned.",
             run="helm-valuetrace . -f prod.yaml"),
        Step("replicaCount is five, from prod.yaml line two. The database password is hidden "
             "automatically. And below the table, the first catch: an unknown key, "
             "imaage.pullPolicy. A typo that Helm would have ignored forever.",
             run="helm-valuetrace . -f prod.yaml"),
        Step("Want the full story of one value? Add --explain and the key. You get every "
             "assignment in order: the chart default 1.25, replaced by prod.yaml line four. The "
             "last surviving assignment wins.",
             run="helm-valuetrace . -f prod.yaml --explain image.tag"),
    ]),
    ("Layers of values files", [
        Step("Real projects stack several files. This example has a development file and a "
             "production file. Both set the replica count, the image tag and a password.",
             run="tail -n +1 development.yaml production.yaml", cwd="layered"),
        Step("ValueTrace merges them exactly like Helm. The later file wins: four replicas and "
             "the tag production, both from production.yaml. Each was assigned three times: by "
             "the chart, by development, and by production. Secrets stay hidden, even inside "
             "lists.",
             run="helm-valuetrace chart -f development.yaml -f production.yaml", cwd="layered"),
        Step("Flags on the command line come last, and they beat every file. Here --set-string "
             "forces the text 007. Without --set-string, Helm would read it as the number seven. "
             "The history shows all four steps: stable, development, production, and then 007.",
             run="helm-valuetrace chart -f development.yaml -f production.yaml "
                 "--set-string image.tag=007 --explain image.tag", cwd="layered"),
        Step("Now a tricky one. Development sets the service type to LoadBalancer. Then "
             "reset.yaml replaces the whole service block with a plain string. And restore.yaml "
             "brings back a service, with only a port. So what is the final type?",
             run="tail -n +1 reset.yaml restore.yaml", cwd="layered"),
        Step("ValueTrace knows: ClusterIP, from the chart defaults, because the reset wiped out "
             "the LoadBalancer. These are the rules that confuse even experienced Helm users, "
             "and they are applied for you.",
             run="helm-valuetrace chart -f development.yaml -f reset.yaml -f restore.yaml "
                 "--explain service.type", cwd="layered"),
    ]),
    ("Every --set flag, and filters", [
        Step("All of Helm's value flags work: --set, --set-string, --set-file, --set-literal and "
             "--set-json. Here --set-json replaces the image with a JSON object. And --path "
             "limits the table to one part of the values, so you see only the image.",
             run="helm-valuetrace . -f prod.yaml --set-json "
                 "'image={\"repository\":\"ghcr.io/acme/shop\",\"tag\":\"2.0\"}' --path image"),
        Step("With --only-overridden you see just the values that somebody changed. Four values "
             "differ from the chart. It is the fastest review of a values file.",
             run="helm-valuetrace . -f prod.yaml --only-overridden"),
    ]),
    ("Helm 3 and Helm 4", [
        Step("Helm 3 and Helm 4 do not always agree. This file holds two YAML documents. Helm 3 "
             "reads only the first one. Helm 4 merges both.",
             run="cat multi.yaml"),
        Step("ValueTrace follows the rules of the Helm you have installed, and you can choose "
             "with --helm-major-version. With Helm 3 rules, replicaCount is three.",
             run="helm-valuetrace . -f multi.yaml --helm-major-version 3 --path replicaCount "
                 "2>/dev/null"),
        Step("With Helm 4 rules, it is eight. We checked this against the real Helm 3 and Helm 4 "
             "programs: they give exactly these answers.",
             run="helm-valuetrace . -f multi.yaml --helm-major-version 4 --path replicaCount "
                 "2>/dev/null"),
    ]),
    ("Guard rails for CI", [
        Step("Warnings are good. Stopping a pipeline is better. With --strict-unknown, an unknown "
             "key makes the command exit with code two. Put it in your CI, and the imaage typo "
             "never reaches production.",
             run='helm-valuetrace . -f prod.yaml --strict-unknown > /dev/null; '
                 'echo "exit code: $?"'),
        Step("If the chart has a JSON schema, ValueTrace checks it. Here, a misspelled key under "
             "image. Look: it even suggests the right name. And with --strict-schema, schema "
             "errors fail the build too.",
             run='helm-valuetrace chart --set image.repostory=oops --strict-schema > /dev/null; '
                 'echo "exit code: $?"', cwd="layered"),
        Step("Two more policies. --deny-source rejects files whose names match a pattern, like a "
             "local file that must never reach production. And --deny-cli-overrides rejects "
             "every --set flag, so each value must come from a reviewed file. Both exit with "
             "code two.",
             run="helm-valuetrace . -f prod.yaml --set replicaCount=9 --deny-cli-overrides "
                 '> /dev/null; echo "exit code: $?"'),
        Step("And --reference-values compares your files with a reference structure. With "
             "--strict-reference, any extra or missing key fails the check.",
             run="helm-valuetrace . -f prod.yaml --reference-values values.yaml "
                 '--strict-reference > /dev/null; echo "exit code: $?"'),
    ]),
    ("Secrets", [
        Step("Secrets are hidden by default: by key name, such as a password or a token, and by "
             "value, such as a URL with a password in it. Add your own with --redact-path for one "
             "exact key, or --redact-pattern for a name pattern. Here, the ingress host is hidden "
             "on request.",
             run="helm-valuetrace . -f prod.yaml --redact-path ingress.host --path ingress "
                 "2>/dev/null"),
        Step("Only when you ask for it with --no-redact does a real secret appear. Never share "
             "that output.",
             run="helm-valuetrace . -f prod.yaml --no-redact --path database 2>/dev/null"),
    ]),
    ("JSON and YAML for scripts", [
        Step("For scripts and other tools, use --output json or yaml. Every assignment, file, "
             "line and type is there, in a stable format that you can feed into anything.",
             run="helm-valuetrace . -f prod.yaml --path replicaCount -o json 2>/dev/null "
                 "| head -26"),
    ]),
    ("Which values are never used?", [
        Step("Now the second big question: which values does the chart never use? --usage "
             "renders the chart with your own helm template, and follows every value into the "
             "rendered Kubernetes objects.",
             run="vt . -f prod.yaml --usage --no-session"),
        Step("image.tag ends up in the Deployment's container image. replicaCount in "
             "spec.replicas. And three values are NOT SEEN: country, the imaage typo, and "
             "legacyFlag. Changing them changes nothing in the output.",
             run="vt . -f prod.yaml --usage --no-session"),
        Step("--where gives both answers for one value: who set it, and exactly which "
             "Kubernetes field it reaches.",
             run="vt . -f prod.yaml --where image.tag --no-session"),
        Step("And --fail-on-unused turns dead values into a failing exit code.",
             run="vt . -f prod.yaml --usage --fail-on-unused --no-session "
                 '> /dev/null; echo "exit code: $?"'),
    ]),
    ("What is wrong?", [
        Step("The report puts it all together: every value with its source and state, then "
             "each problem in plain English, with a fix. country changes type, from a string to "
             "a boolean. imaage is unknown. And NO is read as false: quote it, if you meant the "
             "text.",
             run="vt . -f prod.yaml --report --no-session"),
        Step("--fail-on warning exits with code two when a problem is found. It works in any "
             "CI system.",
             run='vt . -f prod.yaml --report --fail-on warning --no-session '
                 '> /dev/null; echo "exit code: $?"'),
    ]),
    ("Compare two setups", [
        Step("Compare two setups with diff: staging and production, or a branch before and "
             "after a pull request. For each changed key, you see the old and the new value, and "
             "the winning source on both sides.",
             run="helm-valuetrace diff --before-chart . --before-values values.yaml "
                 "--after-chart . --after-values prod.yaml --path replicaCount --path image.tag"),
        Step("--fail-on-changes exits with code five when something changed. It is the perfect "
             "guard for values that must never move.",
             run="helm-valuetrace diff --before-chart . --before-values values.yaml "
                 "--after-chart . --after-values prod.yaml --path replicaCount "
                 '--fail-on-changes > /dev/null 2>&1; echo "exit code: $?"'),
    ]),
    ("A real chart", [
        Step("Does it scale? This is cert-manager, a real public chart, with fifteen hundred "
             "lines of defaults. Over two hundred values, traced in about half a second.",
             run="time helm-valuetrace cert-manager -f cert-manager-prod.yaml | tail -8",
             cwd=".", big=True),
        Step("The usage check renders the chart more than eighty times, testing groups of "
             "values, and it still finishes in seconds.",
             run="vt cert-manager -f cert-manager-prod.yaml --usage --no-session "
                 "| tail -6", cwd=".", big=True),
    ]),
    ("As a Helm plugin", [
        Step("Prefer Helm's own command line? Install ValueTrace as a Helm plugin, with the "
             "install script from the repository.",
             run="./install-local.sh", cwd="@repo"),
        Step("Now helm valuetrace works exactly like the stand-alone command.",
             run="helm valuetrace . -f prod.yaml --path replicaCount 2>/dev/null"),
    ]),
    ("Advanced investigations", [
        Step("Five advanced commands go further, by rendering the chart with Helm. render-check "
             "renders it several times, and confirms that the output is stable, with no random "
             "or time-based differences.",
             run="helm-valuetrace render-check ./chart -f before.yaml | head -3",
             cwd="investigation"),
        Step("impact compares two configurations, and lists the rendered fields that the change "
             "touches: a ConfigMap's data, a Service selector, the replicas, and the container "
             "image.",
             run="helm-valuetrace impact ./chart --before-values before.yaml --after-values "
                 "after-release.yaml --helm-major-version 4 | head -12", cwd="investigation"),
        Step("diagnose checks a change against known risks. It found one: after this change, "
             "the Service no longer matches the Pods of the Deployment. That is the kind of "
             "mistake that silently breaks traffic.",
             run="helm-valuetrace diagnose ./chart --before-values before.yaml --after-values "
                 "after-release.yaml --helm-major-version 4 | head -9", cwd="investigation"),
        Step("Four values changed. Which one caused it? autopsy tests smaller and smaller parts "
             "of the change, and keeps the smallest one that still breaks the Service: one "
             "change out of four. Export it, and there is the culprit: serviceTarget, set to "
             "missing.",
             run="helm-valuetrace autopsy ./chart --before-values before.yaml --after-values "
                 "after-release.yaml --rule SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH "
                 "--helm-major-version 4 --export-reduction reduction | head -6 && "
                 "cat reduction/retained.values.json", cwd="investigation"),
        Step("And whynot answers the opposite question: why is a resource missing? We expect an "
             "Ingress, but none is rendered. whynot flips the chart's switches, one experiment "
             "at a time, and finds the one that makes the Ingress appear: publishRoute, true.",
             run="helm-valuetrace whynot ./chart -f before.yaml --expect-kind Ingress "
                 "--helm-major-version 4 --export-witnesses witnesses | head -5 && "
                 "cat witnesses/witness-000001.values.json", cwd="investigation"),
    ]),
    ("Summary", [
        Step("That is the whole command line. Where every value comes from, what is never used, "
             "and what is wrong. Policies for CI, comparisons, and deep investigations. All "
             "local and read-only, with secrets hidden. Next, watch the terminal app tour, where "
             "all of this lives on one interactive screen. Helm ValueTrace is free and open "
             "source. Try it on your own charts today.",
             card=("Try it today", ["github.com/aboodcs/helm-valuetrace",
                                    "Free and open source  ·  MIT license"], [
                 "helm-valuetrace CHART -f values.yaml",
                 "vt CHART -f values.yaml --usage",
                 "vt CHART -f values.yaml --report"])),
    ]),
]  # fmt: skip

# ----- the terminal-app tour ------------------------------------------------------------
TUI: list[Chapter] = [
    ("Welcome", [
        Step("Commands are great for scripts. But when you want to explore, the terminal app "
             "puts every answer on one screen: every value with its history, the unused values, "
             "the problems, and the files. Each one is a single key away. Let's take the full "
             "tour.",
             card=("The terminal app", ["vt: every answer on one screen",
                                        "Five views  ·  one key each"], [])),
    ]),
    ("Choose a chart", [
        Step("Start it with no arguments. Step one: choose your chart. Type the chart folder, "
             "or pick one that the app found near you. There is also a built-in demo chart "
             "that is safe to explore.",
             launch="vt", cwd="."),
        Step("We type the name of our chart folder, and press Enter.",
             keys=list("shop") + [ENTER], label="shop  Enter"),
    ]),
    ("Choose the values files", [
        Step("Step two: the values files, in the same order that you give Helm. On the left, "
             "your files. On the right, the selection, from the lowest to the highest priority. "
             "The chart defaults always come first.",
             keys=[]),
        Step("Type a file name, and press Enter. We add the staging file first.",
             keys=list("shop/staging.yaml") + [ENTER], label="shop/staging.yaml  Enter"),
        Step("Then the production file. The order matters: a later file wins, so production "
             "now beats staging.",
             keys=list("shop/prod.yaml") + [ENTER], label="shop/prod.yaml  Enter"),
        Step("Shift Tab moves to the selection. Capital K moves the selected file earlier. Now "
             "staging would win, which is not what we want.",
             keys=[SHIFT_TAB, "K"], label="Shift+Tab  K"),
        Step("Capital J moves it back down.",
             keys=["J"], label="J"),
        Step("We don't need staging here at all. Select it, and press d to remove it.",
             keys=[UP, "d"], label="Up  d"),
        Step("Tab goes back to the input. You can add --set flags here too, exactly as on the "
             "command line.",
             keys=[TAB] + list("--set replicaCount=7") + [ENTER],
             label="Tab  --set replicaCount=7  Enter"),
        Step("When you are ready, Control R starts the analysis.",
             keys=[CTRL_R], label="Ctrl+R", settle=4.0),
    ]),
    ("View 1: Values", [
        Step("This is the main screen. At the top: the chart, the number of sources, the "
             "number of warnings, and the Helm version whose rules are used. Below it, the five "
             "views, one key each.",
             keys=[]),
        Step("On the left, every final value with its state: changed, default, secret, or "
             "warning. On the right, the details of the selected value. country is already "
             "explaining its problems: a type change, and NO read as false, with the fix.",
             keys=[]),
        Step("Move with the arrow keys. replicaCount is seven, set by the --set flag. The "
             "history shows every step: two from the chart, five from prod.yaml, seven from the "
             "command line. And Used in: the Deployment's spec.replicas.",
             keys=[DOWN] * 8, label="Down x8"),
        Step("Go up to the database password. Its state is secret: the value is hidden, because "
             "the name looks sensitive. Its source and its history are still shown.",
             keys=[UP] * 7, label="Up x7"),
    ]),
    ("Filter and search", [
        Step("Press f to filter by state. First, only the values that changed.",
             keys=["f"], label="f"),
        Step("Press f again for the values that were added. Here, our typo. Keep pressing f to "
             "see the secrets, then only the problems, and then everything again.",
             keys=["f"], label="f"),
        Step("Press / to filter by name. Type part of a name, ing, and only the ingress values "
             "remain.",
             keys=["f", "f", "f", "/", "i", "n", "g"], label="/ ing"),
        Step("Escape clears the filter.",
             keys=[ESC], label="Esc"),
    ]),
    ("The tree", [
        Step("Press t for a tree, grouped like your YAML. Right opens a branch, and left closes "
             "it. Star opens everything below the selected branch.",
             keys=["t", DOWN, DOWN, RIGHT], label="t  Down x2  Right"),
        Step("And c closes everything again.",
             keys=["c"], label="c"),
        Step("Press t again to go back to the flat list. And a colon with part of a name jumps "
             "straight to any value: here, country.",
             keys=["t", ":"] + list("country") + [ENTER], label="t   :country  Enter"),
    ]),
    ("Open the file", [
        Step("Enter opens the file, at the exact line that set the value. Here is prod.yaml, "
             "with line seven, the country line, marked as the winner. Inside a file, / "
             "searches the text.",
             keys=[ENTER], label="Enter"),
        Step("Escape goes back.",
             keys=[ESC], label="Esc"),
    ]),
    ("View 2: Unused", [
        Step("View two: the unused values. The app rendered the chart with Helm, and traced "
             "every value into the output. Three values change nothing at all.",
             keys=["2"], label="2", settle=5.0),
        Step("For each one, it says why. The imaage typo is not in the chart's defaults: check "
             "the spelling. And no rendered field changed when it changed.",
             keys=[DOWN], label="Down"),
        Step("And legacyFlag: still in the chart's values.yaml, but no template reads it any "
             "more. A good candidate for clean-up, after you check.",
             keys=[DOWN], label="Down"),
    ]),
    ("View 3: Problems", [
        Step("View three: the problems. Each one has a level, an explanation of why it matters, "
             "and the exact place in your files.",
             keys=["3"], label="3"),
        Step("Here: NO is read as false. If you meant the text, quote it.",
             keys=[DOWN, DOWN], label="Down x2"),
        Step("Press i to show the notes too: which values were overridden, and which are "
             "sensitive.",
             keys=["i"], label="i"),
    ]),
    ("View 4: Sources", [
        Step("View four: the sources, in the order Helm reads them, with the number of values "
             "that each one sets. Later sources win.",
             keys=["4"], label="4"),
        Step("On a source, Enter shows the file. On a line, it shows that value.",
             keys=[DOWN, ENTER], label="Down  Enter"),
    ]),
    ("View 5: Help", [
        Step("View five is the help: every key, every view, the commands, the colours, and the "
             "rules for which value wins. The ? key brings you here from anywhere.",
             keys=[ESC, "5"], label="5"),
        Step("Words and colours explains every state: default, changed, added, secret, unused, "
             "not sure, warning and error.",
             keys=[DOWN] * 8, label="Down x8"),
        Step("And which value wins, from the weakest to the strongest: the defaults of "
             "subcharts, the chart's own values.yaml, the -f files in order, and finally --set, "
             "which beats every file.",
             keys=[DOWN], label="Down"),
    ]),
    ("Commands", [
        Step("The colon key opens the command line. history, and a value name, shows which "
             "files set that value. You can also type any part of a value name, to jump "
             "straight to it.",
             keys=["1", ":"] + list("history image.tag") + [ENTER],
             label=":history image.tag  Enter"),
        Step(":tour shows the short introduction again, whenever you need it. Any key closes "
             "it.",
             keys=[":"] + list("tour") + [ENTER], label=":tour  Enter"),
    ]),
    ("Compare two setups", [
        Step("Now one of the best features. :compare puts this setup next to another one. By "
             "default, the other side is the chart defaults alone: five values differ.",
             keys=[":"] + list("compare") + [ENTER], label=":compare  Enter", settle=3.0),
        Step("Press b to choose what to compare with: the chart defaults, the same setup "
             "without its last file or without its --set flags, or another list of files.",
             keys=["b"], label="b"),
        Step("Let's compare production with staging. Image 1.26 against 1.27 r c 1. The "
             "ingress is on in production only. replicaCount is no longer a difference, "
             "because the same --set applies to both sides. And the imaage typo exists only in "
             "production.",
             keys=[DOWN, DOWN, DOWN, ENTER] + list("shop/staging.yaml") + [ENTER],
             label="Down x3  Enter  shop/staging.yaml  Enter", settle=3.0),
        Step("Press u to show the unchanged values too. They are marked with an equals sign.",
             keys=["u"], label="u"),
    ]),
    ("Tricky merges", [
        Step("Remember the tricky case from the layered example? Here it is in the app: a "
             "development file, a file that resets the whole service, and one that restores it.",
             launch="vt chart -f development.yaml -f reset.yaml -f restore.yaml "
                    "--analyze --no-session", cwd="layered"),
        Step("The history explains it at a glance. Development set LoadBalancer. reset.yaml "
             "replaced the whole service with a string. So the chart's ClusterIP came back, and "
             "it wins. Exactly what Helm does.",
             keys=[":"] + list("history service.type") + [ENTER],
             label=":history service.type  Enter"),
    ]),
    ("A real chart", [
        Step("On a real chart, cert-manager, with over two hundred values, the same screens "
             "open in a moment.",
             launch="vt cert-manager -f cert-manager-prod.yaml --analyze "
                    "--no-session", cwd=".", big=True),
        Step("View two renders the chart dozens of times, and lists the values that change "
             "nothing in this setup.",
             keys=["2"], label="2", settle=20.0, big=True),
        Step("And the filter finds any value at once. Here, everything about the webhook.",
             keys=["1", "/"] + list("webhook.replica"), label="1  / webhook.replica", big=True),
    ]),
    ("Safety", [
        Step("Secrets are hidden everywhere. If you start the app with --no-redact, a REDACTION "
             "OFF warning stays on the screen the whole time, so you never share it by accident.",
             launch="vt . -f prod.yaml --analyze --no-redact --no-session"),
        Step("The app remembers your last chart and the order of your files, never the values. "
             "--no-session turns that off, and --clear-session deletes it. Press q to quit.",
             keys=["q"], label="q"),
    ]),
    ("Summary", [
        Step("That is the terminal app. Five views: values, unused, problems, sources and help. "
             "Filters, a tree, the files themselves, a command line, and a comparison of two "
             "setups. Everything local, read-only, with secrets hidden. Helm ValueTrace is free "
             "and open source. Try it on your own charts today.",
             card=("Try it today", ["github.com/aboodcs/helm-valuetrace",
                                    "Free and open source  ·  MIT license"], [
                 "vt", "vt CHART -f values.yaml"])),
    ]),
]  # fmt: skip
TOURS = {"cli": ("The command-line tour", CLI), "tui": ("The terminal-app tour", TUI)}


# ----- the spoken words -------------------------------------------------------------------
WORDS = [
    ("helm-valuetrace", "helm value trace"), ("valuetrace-tui", "value trace T U I"),
    ("ValueTrace", "Value Trace"), ("YAML", "yammel"), ("JSON", "jason"), ("CI", "C I"),
    ("nginx", "engine X"), ("pipx", "pip X"), ("cert-manager", "cert manager"),
    ("007", "zero zero seven"), ("r c 1", "R C one"), ("imaage", "imah-age"),
    ("Ctrl+R", "control R"), ("Press / ", "Press slash "), (", / ", ", slash "),
    ("The ? key", "The question mark key"), (":compare", "colon compare"),
    ("NOT SEEN", "not seen"), ("NO ", "no "), ("REDACTION OFF", "redaction off"),
]  # fmt: skip


def spoken(text: str) -> str:
    for a, b in WORDS:
        text = text.replace(a, b)
    text = re.sub(r"(\d)\.(\d)", r"\1 point \2", text)
    text = re.sub(r"\b(\w+)\.(yaml|json)\b", r"\1 dot \2", text)
    text = text.replace(" dot yaml", " dot yammel").replace(" dot json", " dot jason")
    text = re.sub(r"--([a-z][a-z-]*)", lambda m: m.group(1).replace("-", " "), text)
    text = re.sub(r"(\w)\.(\w)", r"\1 dot \2", text)
    return re.sub(r"([a-z])([A-Z])", r"\1 \2", text)


def voice_file(text: str) -> Path:
    key = hashlib.sha256(f"{VOICE}|{SPEED}|{spoken(text)}".encode()).hexdigest()[:20]
    return VOICE_DIR / f"{key}.wav"


def steps(tour: str) -> list[tuple[int, str, Step]]:
    out = []
    for number, (title, chapter) in enumerate(TOURS[tour][1], 1):
        for step in chapter:
            if step.big and not BIG_CHART:
                continue
            out.append((number, title, step))
    return out


def make_voice(model: str, voices: str) -> None:
    import soundfile
    from kokoro_onnx import Kokoro

    VOICE_DIR.mkdir(exist_ok=True)
    kokoro = Kokoro(model, voices)
    for tour in TOURS:
        for _, _, step in steps(tour):
            path = voice_file(step.say)
            if not path.exists():
                samples, rate = kokoro.create(spoken(step.say), voice=VOICE, speed=SPEED,
                                              lang="en-us")  # fmt: skip
                soundfile.write(path, samples, rate, subtype="PCM_16")
                print(f"  {len(samples) / rate:5.1f} s  {step.say[:70]}", flush=True)


# ----- recording real output ------------------------------------------------------------
def workspace() -> None:
    if WORK.exists():
        if not (WORK / ".valuetrace-tour").exists():
            raise SystemExit(f"{WORK} exists and was not made by this script")
        shutil.rmtree(WORK)
    WORK.mkdir()
    (WORK / ".valuetrace-tour").touch()
    shutil.copytree(DEMO, WORK / "shop")
    shutil.copytree(ROOT / "examples" / "layered", WORK / "layered")
    shutil.copytree(ROOT / "examples" / "investigation", WORK / "investigation")
    (WORK / "shop" / "multi.yaml").write_text("replicaCount: 3\n---\nreplicaCount: 8\n")
    (WORK / "shop" / "staging.yaml").write_text(
        '# Staging: fewer replicas, the next image\nreplicaCount: 1\nimage:\n  tag: "1.27-rc1"\n'
    )
    if BIG_CHART:
        shutil.copytree(BIG_CHART, WORK / "cert-manager")
        (WORK / "cert-manager-prod.yaml").write_text(
            "replicaCount: 3\ncrds:\n  enabled: true\nprometheus:\n  enabled: true\n"
            "webhook:\n  replicaCount: 2\n"
        )
    for name in ("home", "helm"):
        (WORK / f".{name}").mkdir()


def environment() -> dict[str, str]:
    env = {k: os.environ[k] for k in ("PATH", "HELM_BIN", "LANG") if k in os.environ}
    helm = WORK / ".helm"
    env.update(
        TERM="xterm-256color", HOME=str(WORK / ".home"), HELM_CONFIG_HOME=str(helm / "config"),
        HELM_DATA_HOME=str(helm / "data"), HELM_CACHE_HOME=str(helm / "cache"),
        HELM_PLUGINS=str(helm / "data" / "plugins"), PYTHONDONTWRITEBYTECODE="1",
    )  # fmt: skip
    return env


def folder(cwd: str) -> Path:
    return ROOT if cwd == "@repo" else (WORK / cwd).resolve()


def title_of(cwd: str) -> str:
    return "helm-valuetrace" if cwd == "@repo" else f"~/{(WORK / cwd).resolve().name}"


class Terminal:
    """One program in a pseudo-terminal; frame() copies what is on the screen now."""

    def __init__(self, command: list[str], cwd: Path) -> None:
        import fcntl
        import pty
        import struct
        import termios

        import pyte
        from make_screenshots import Screen

        self.screen = Screen(COLS, ROWS)
        self.stream = pyte.ByteStream(self.screen)
        env = environment()
        env.update(COLUMNS=str(COLS), LINES=str(ROWS))
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.chdir(cwd)
            os.execvpe(command[0], command, env)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))

    def pump(self, seconds: float) -> bool:
        import select

        end, got = time.monotonic() + seconds, False
        while time.monotonic() < end:
            if select.select([self.fd], [], [], 0.05)[0]:
                try:
                    data = os.read(self.fd, 65536)
                except OSError:
                    return got
                if not data:
                    return got
                self.stream.feed(data)
                got = True
        return got

    def settle(self, quiet: float = 0.8, limit: float = 30.0) -> None:
        end = time.monotonic() + limit
        while time.monotonic() < end and self.pump(quiet):
            pass

    def wait_exit(self, limit: float = 120.0) -> None:
        """For a shell command: read everything until the program has finished."""
        end = time.monotonic() + limit
        while time.monotonic() < end:
            self.pump(0.3)
            done, _ = os.waitpid(self.pid, os.WNOHANG)
            if done:
                self.pump(0.3)
                return

    def text(self) -> str:
        return "\n".join(self.screen.display)

    def frame(self) -> list[list[tuple]]:
        from make_screenshots import COLORS

        def rgb(name: str, default: tuple) -> tuple:
            if name == "default":
                return default
            value = COLORS.get(name) or f"#{name}"
            return tuple(int(value[i : i + 2], 16) for i in (1, 3, 5))

        rows = []
        for y in range(ROWS):
            line = self.screen.buffer[y]
            row = []
            for x in range(COLS):
                ch = line[x]
                fg, bg = rgb(ch.fg, FG), rgb(ch.bg, TERM_BG)
                if ch.reverse:
                    fg, bg = bg, fg
                if ch.strikethrough and ch.fg == "default":  # faint text
                    fg = FAINT
                row.append((ch.data, fg, bg, ch.bold))
            rows.append(row)
        return rows

    def close(self) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(self.pid, signal.SIGKILL)
        with contextlib.suppress(ChildProcessError):
            os.waitpid(self.pid, 0)


def shell_frame(command: str, cwd: str) -> list[list[tuple]]:
    script = f'printf "\\033[1;32m$\\033[0m %s\\n" {quote(command)}; {command}'
    term = Terminal(["bash", "--norc", "--noprofile", "-c", script], folder(cwd))
    term.wait_exit()
    shot = term.frame()
    term.close()
    return shot


def quote(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def typed(command: str, upto: int) -> list[list[tuple]]:
    blank = [[(" ", FG, TERM_BG, False)] * COLS for _ in range(ROWS)]
    line = ("$ " + command[:upto] + "█")[: COLS * 3]
    for i, ch in enumerate(line):
        y, x = divmod(i, COLS)
        blank[y][x] = (ch, (152, 195, 121) if i == 0 else FG, TERM_BG, i == 0)
    return blank


# ----- drawing ----------------------------------------------------------------------------
W, H = 1920, 1080
COLS, ROWS = 118, 28
BG, TERM_BG, FG, FAINT = (13, 17, 23), (22, 25, 31), (214, 217, 224), (133, 139, 152)
ACCENT, MUTED, WHITE = (47, 129, 247), (139, 148, 158), (240, 246, 252)
FONTS = "/usr/share/fonts/truetype/"
MONO, MONO_B = FONTS + "dejavu/DejaVuSansMono.ttf", FONTS + "dejavu/DejaVuSansMono-Bold.ttf"
SANS, SANS_B = FONTS + "dejavu/DejaVuSans.ttf", FONTS + "dejavu/DejaVuSans-Bold.ttf"
CELL_H, TERM_Y = 28, 64


@functools.cache
def font(path: str, size: int):
    from PIL import ImageFont

    return ImageFont.truetype(path, size)


def draw_terminal(img, shot, title: str) -> None:
    from PIL import ImageDraw

    d = ImageDraw.Draw(img)
    mono, mono_b = font(MONO, 24), font(MONO_B, 24)
    cell_w = mono.getlength("M")
    tw = int(cell_w * COLS) + 40
    th = CELL_H * ROWS + 30
    x0 = (W - tw) // 2
    d.rounded_rectangle((x0, TERM_Y, x0 + tw, TERM_Y + th + 36), 16, fill=TERM_BG,
                        outline=(48, 54, 61), width=2)  # fmt: skip
    d.rounded_rectangle((x0, TERM_Y, x0 + tw, TERM_Y + 36), 16, fill=(32, 36, 44))
    d.rectangle((x0, TERM_Y + 20, x0 + tw, TERM_Y + 36), fill=(32, 36, 44))
    for i, c in enumerate([(255, 95, 86), (255, 189, 46), (39, 201, 63)]):
        d.ellipse((x0 + 18 + i * 24, TERM_Y + 11, x0 + 32 + i * 24, TERM_Y + 25), fill=c)
    d.text((x0 + tw // 2, TERM_Y + 18), title, font=font(SANS, 18), fill=MUTED, anchor="mm")
    ox, oy = x0 + 20, TERM_Y + 50
    for y, row in enumerate(shot):
        x = 0
        while x < COLS:
            ch, fg, bg, bold = row[x]
            run, end = ch, x + 1
            while end < COLS and row[end][1:] == (fg, bg, bold):
                run += row[end][0]
                end += 1
            px = ox + x * cell_w
            if bg != TERM_BG:
                box = (px, oy + y * CELL_H, ox + end * cell_w, oy + (y + 1) * CELL_H)
                d.rectangle(box, fill=bg)
            if run.strip():
                d.text((px, oy + y * CELL_H + 2), run, font=mono_b if bold else mono, fill=fg)
            x = end


def draw_frame(shot, title: str, tour: str, chapter: str, caption: str, label: str):
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    d.text((40, 32), "Helm ValueTrace", font=font(SANS_B, 22), fill=WHITE, anchor="lm")
    d.text((272, 32), "·  " + tour, font=font(SANS, 20), fill=MUTED, anchor="lm")
    d.text((W - 40, 32), chapter, font=font(SANS_B, 22), fill=ACCENT, anchor="rm")
    if shot is not None:
        draw_terminal(img, shot, title)
    if label:
        f = font(SANS_B, 26)
        width = d.textlength(label, font=f) + 44
        x, y = W - 60 - width, TERM_Y + 50 + CELL_H * ROWS - 64
        d.rounded_rectangle((x, y, x + width, y + 50), 12, fill=ACCENT)
        d.text((x + width / 2, y + 25), label, font=f, fill="white", anchor="mm")
    draw_caption(d, caption)
    return img


def draw_caption(d, caption: str) -> None:
    f = font(SANS, 30)
    lines = textwrap.wrap(caption, 92)[:2]
    top = H - 30 - 44 * len(lines)
    for i, line in enumerate(lines):
        x, y = W / 2, top + i * 44 + 20
        width = d.textlength(line, font=f)
        d.rectangle((x - width / 2 - 14, y - 22, x + width / 2 + 14, y + 22), fill=(0, 0, 0))
        d.text((x, y), line, font=f, fill=WHITE, anchor="mm")


def draw_card(card, tour: str, chapter: str, caption: str):
    from PIL import Image, ImageDraw

    title, lines, code = card
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    d.text((40, 32), "Helm ValueTrace", font=font(SANS_B, 22), fill=WHITE, anchor="lm")
    d.text((272, 32), "·  " + tour, font=font(SANS, 20), fill=MUTED, anchor="lm")
    d.text((W - 40, 32), chapter, font=font(SANS_B, 22), fill=ACCENT, anchor="rm")
    y = 300 if code else 380
    d.text((W // 2, y), title, font=font(SANS_B, 72), fill=WHITE, anchor="mm")
    y += 90
    for line in lines:
        d.text((W // 2, y), line, font=font(SANS, 34), fill=(175, 184, 193), anchor="mm")
        y += 54
    if code:
        mono = font(MONO, 26)
        box_w = max(d.textlength(c, font=mono) for c in code) + 80
        y += 20
        d.rounded_rectangle(((W - box_w) / 2, y, (W + box_w) / 2, y + 40 + 44 * len(code)), 14,
                            fill=TERM_BG, outline=(48, 54, 61), width=2)  # fmt: skip
        for i, c in enumerate(code):
            d.text(((W - box_w) / 2 + 40, y + 22 + i * 44), c, font=mono, fill=FG)
    draw_caption(d, caption)
    return img


# ----- the timeline -----------------------------------------------------------------------
def chunks(text: str) -> list[str]:
    """Caption pieces of at most two lines, cut at sentence ends where possible."""
    pieces: list[str] = []
    for sentence in re.split(r"(?<=[.?!:])\s+", text):
        if pieces and len(pieces[-1]) + len(sentence) < 160:
            pieces[-1] += " " + sentence
        else:
            pieces.append(sentence)
    out = []
    for piece in pieces:
        lines = textwrap.wrap(piece, 92)
        out += [" ".join(lines[i : i + 2]) for i in range(0, len(lines), 2)]
    return out


def wav_seconds(path: Path) -> float:
    with wave.open(str(path)) as w:
        return w.getnframes() / w.getframerate()


class Film:
    def __init__(self, name: str) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix=f"vt-{name}-"))
        self.frames: list[tuple[Path, float]] = []
        self.audio: list[tuple[float, Path]] = []  # (start second, file)
        self.now = 0.0

    def add(self, img, seconds: float) -> None:
        path = self.dir / f"{len(self.frames):05d}.png"
        img.save(path, compress_level=1)
        self.frames.append((path, seconds))
        self.now += seconds


def build(tour: str, gif_from: list | None = None) -> Path:
    name, chapters = TOURS[tour]
    film = Film(tour)
    term: Terminal | None = None
    title = ""
    shot = None
    total = len(chapters)
    for number, chapter, step in steps(tour):
        head = f"{number} / {total}   {chapter}"
        audio = voice_file(step.say)
        if not audio.exists():
            raise SystemExit("run the voice step first: " + step.say[:50])
        speech = wav_seconds(audio)
        pieces = chunks(step.say)
        start = film.now
        film.audio.append((start, audio))
        visual: list[tuple[object, float]] = []  # frames shown before the caption timing
        if step.card:
            pass
        elif step.run:
            if term:
                term.close()
                term = None
            title = title_of(step.cwd)
            for upto in range(0, len(step.run) + 1, max(1, len(step.run) // 24)):
                visual.append((typed(step.run, upto), 1 / FPS * 2))
            shot = shell_frame(step.run, step.cwd)
        elif step.launch:
            if term:
                term.close()
            title = "vt"
            for upto in range(0, len(step.launch) + 1, max(1, len(step.launch) // 16)):
                visual.append((typed(step.launch, upto), 1 / FPS * 2))
            term = Terminal(step.launch.split(), folder(step.cwd))
            term.settle(quiet=1.0, limit=10)
            if "welcome" in term.text():
                os.write(term.fd, b"x")
                term.settle()
            shot = term.frame()
        else:
            assert term is not None, step.say
            if "Press any key to start" in term.text():  # the welcome box takes one key
                os.write(term.fd, b"x")
                term.settle(quiet=0.6, limit=3)
            for key in step.keys:
                os.write(term.fd, key.encode())
                term.pump(0.25)
                if len(step.keys) > 1:
                    visual.append((term.frame(), 0.22))
            if step.keys:
                term.settle(quiet=0.6, limit=step.settle + 2)
                term.pump(step.settle if step.settle > 2 else 0.3)
            if "Press any key to start" in term.text() and "tour" not in "".join(step.keys):
                os.write(term.fd, b"x")
                term.settle(quiet=0.6, limit=3)
            shot = term.frame()
        lead = sum(s for _, s in visual)
        length = max(speech + 0.9, lead + 2.0)
        # caption pieces follow the voice, in proportion to their length
        weights = [len(p) for p in pieces]
        times = [speech * w / sum(weights) for w in weights]
        times[-1] += length - speech
        shown = 0.0
        visual_iter = list(visual)
        for piece, seconds in zip(pieces, times, strict=True):
            left = seconds
            while visual_iter and left > 0:
                img_shot, s = visual_iter.pop(0)
                film.add(draw_frame(img_shot, title, name, head, piece, step.label), s)
                left -= s
            if left > 0:
                img = (draw_card(step.card, name, head, piece) if step.card
                       else draw_frame(shot, title, name, head, piece, step.label))  # fmt: skip
                film.add(img, left)
                if gif_from is not None and tour == "tui" and not step.card:
                    gif_from.append((img, min(left, 2.4)))
            shown += seconds
        for img_shot, s in visual_iter:  # typing longer than the speech
            film.add(draw_frame(img_shot, title, name, head, pieces[-1], step.label), s)
        print(f"  {head[:40]:40} {film.now:6.1f} s", flush=True)
    if term:
        term.close()
    return encode(film, TOURS_OUT / f"helm-valuetrace-{tour}-tour.mp4")


def encode(film: Film, out: Path) -> Path:
    import imageio_ffmpeg

    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    listing = film.dir / "frames.txt"
    with listing.open("w") as f:
        for path, seconds in film.frames:
            f.write(f"file '{path}'\nduration {seconds:.4f}\n")
        f.write(f"file '{film.frames[-1][0]}'\n")
    sound = film.dir / "voice.wav"
    with wave.open(str(film.audio[0][1])) as w:
        rate, width, channels = w.getframerate(), w.getsampwidth(), w.getnchannels()
    with wave.open(str(sound), "wb") as out_wav:
        out_wav.setnchannels(channels)
        out_wav.setsampwidth(width)
        out_wav.setframerate(rate)
        written = 0
        for start, path in film.audio:
            gap = int(start * rate) - written
            out_wav.writeframes(b"\0" * (max(0, gap) * width * channels))
            written += max(0, gap)
            with wave.open(str(path)) as w:
                data = w.readframes(w.getnframes())
            out_wav.writeframes(data)
            written += len(data) // (width * channels)
        rest = int(film.now * rate) - written
        out_wav.writeframes(b"\0" * (max(0, rest) * width * channels))
    subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
         "-i", str(sound), "-vf", f"fps={FPS},format=yuv420p", "-c:v", "libx264",
         "-preset", "slow", "-crf", "28", "-tune", "stillimage", "-c:a", "aac", "-b:a", "96k",
         "-movflags", "+faststart", "-shortest", str(out)],
        check=True,
    )  # fmt: skip
    shutil.rmtree(film.dir)
    return out


def gif(frames: list) -> Path:
    import imageio_ffmpeg

    out = MEDIA / "tui-preview.gif"
    work = Path(tempfile.mkdtemp(prefix="vt-gif-"))
    listing = work / "frames.txt"
    with listing.open("w") as f:
        for i, (img, seconds) in enumerate(frames):
            path = work / f"{i:04d}.png"
            img.resize((960, 540)).save(path)
            f.write(f"file '{path}'\nduration {seconds:.3f}\n")
        f.write(f"file '{path}'\n")
    subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-f", "concat", "-safe",
         "0", "-i", str(listing), "-vf",
         "fps=8,split[a][b];[a]palettegen=max_colors=96[p];[b][p]paletteuse=dither=none",
         str(out)],
        check=True,
    )  # fmt: skip
    shutil.rmtree(work)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("what", choices=["voice", "video"])
    parser.add_argument("--model", help="kokoro-v1.0.onnx (voice)")
    parser.add_argument("--voices", help="voices-v1.0.bin (voice)")
    parser.add_argument("--only", choices=list(TOURS), help="make one tour only (video)")
    args = parser.parse_args()
    if args.what == "voice":
        if not (args.model and args.voices):
            parser.error("voice needs --model and --voices")
        make_voice(args.model, args.voices)
        return 0
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    MEDIA.mkdir(parents=True, exist_ok=True)
    TOURS_OUT.mkdir(parents=True, exist_ok=True)
    workspace()
    preview: list = []
    for tour in [args.only] if args.only else list(TOURS):
        print(f"recording the {tour} tour ...", flush=True)
        out = build(tour, preview)
        size = out.stat().st_size / 2**20
        print(f"wrote {out.relative_to(ROOT)} ({size:.1f} MB)")
    if preview:
        path = gif(preview[2:16])
        print(f"wrote {path.relative_to(ROOT)} ({path.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
