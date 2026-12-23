"""Plain English for the status codes of the rendering commands.

JSON output keeps the codes only; text output adds the sentence below them.
Sentences never contain user data.
"""

from __future__ import annotations

_HELM_FAILED = (
    "Helm could not render the chart. Its message is hidden because it can contain values; "
    "run 'helm template CHART -f FILE' yourself to read it."
)
_NOT_RENDERED = (
    "At least one rendering could not be used: Helm failed, or its output could not be compared. "
    "'helm-valuetrace render-check CHART -f FILE' shows the reason for each rendering."
)
# Advice to run the command that is printing the message is dropped (B14); this replaces it.
_SAME_COMMAND = {
    "render-check": "The 'Sample' lines above give the reason for each rendering.",
    "impact": "Check that 'helm template CHART -f FILE' renders with each side's files.",
    "diagnose": "Check that 'helm template CHART -f FILE' renders with these files.",
}
_CHANGED = "A file changed during the run. Try again when nothing is writing to the chart."
_LIMIT = "The chart or its output is larger than this command accepts. Try a smaller chart."
_IGNORE_FILE = "Check .helmignore: use plain UTF-8 text with patterns that Helm supports."
_MANIFEST_YAML = (
    "Helm's output is not plain Kubernetes YAML this command can compare: a document that is "
    "not a mapping, an integer outside 64 bits, or invalid YAML. 'helm valuetrace CHART' and "
    "'diff' still work for this chart."
)
_UNKNOWN_CODE = "See the command's docs page for this code."
_INTERNAL = (
    "The check stopped and its details are hidden to protect values. Run it again; "
    "if it repeats, please report the code above."
)
_NOT_PROVEN = (
    "The result could not be confirmed, so no answer is given. This is not an error in your chart."
)
_BUDGET = "The search stopped at its budget. Raise --max-renders, or test fewer changes."
_TIME = "The time limit was reached. Raise --timeout or --total-timeout."
_UNSTABLE = (
    "Rendering gives a different result each time, often because of random values or "
    "timestamps. Check with 'helm-valuetrace render-check CHART'."
)
_FILE = "Check that every file exists, is readable and is valid YAML."
_LINK = (
    "A link in the chart was not followed: it points outside the chart folder, to nothing, "
    "to a special file, or makes a loop. 'helm-valuetrace CHART' names the link."
)
_HELM_MISSING = "Helm was not found. Install it, or pass --helm-executable FILE."
_SCOPE = "This chart or change is outside what the command supports; see the command's docs page."

STATUS_HELP: dict[str, str] = {
    # Wrong request
    "INVALID_SAMPLE_COUNT": "Use --samples with a number from 2 to 20.",
    "INVALID_IMPACT_REQUEST": "Use --samples from 2 to 10 and at most 32 values files.",
    "INVALID_WHYNOT_REQUEST": "Use --samples 2-5, --max-candidates 1-32, --max-renders 1-200 and "
    "--total-timeout up to 300. --set options are not supported here: put those values in a "
    "file and pass it with -f.",
    "INVALID_AUTOPSY_REQUEST": "Use --samples 2-5, --max-changes 1-16, --max-evaluations 1-128, "
    "--max-renders 1-512 and --total-timeout up to 300.",
    "INVALID_EXECUTION_LIMITS": "--timeout and --max-output-bytes must be positive and within "
    "the documented maximum.",
    "INVALID_RENDER_CONTEXT": "Check --release-name and --namespace (lowercase letters, digits "
    "and '-'), --kube-version (like 1.30.0) and --api-versions.",
    "INVALID_HELM_VERSION_SELECTION": "--helm-version needs an exact version, like v4.3.0.",
    "UNSUPPORTED_HELM_OVERRIDE": "--set-file is not supported here: put the value in a file and "
    "pass it with -f.",
    "INVALID_HELM_OVERRIDE": "Write overrides as KEY=VALUE.",
    "INVALID_LOCAL_CHART": "Give the folder that contains Chart.yaml.",
    "UNSUPPORTED_IMPACT_CHART": "Give an unpacked application chart folder with Chart.yaml.",
    "PACKAGED_DEPENDENCIES_UNSUPPORTED": "Unpack the .tgz files in charts/ first. "
    "'helm valuetrace CHART' and 'diff' read them as they are.",
    # Helm
    "HELM_EXECUTION_UNAVAILABLE": _HELM_MISSING,
    "LOCAL_INPUT_OR_EXECUTABLE_UNAVAILABLE": "Helm or an input file was not found. Install Helm "
    "or pass --helm-executable FILE, and check the file paths.",
    "HELM_VERSION_UNAVAILABLE": "The program given as Helm did not report a version. "
    "Check --helm-executable.",
    "INCOMPATIBLE_HELM_VERSION": "Only Helm 3 and Helm 4 are supported.",
    "HELM_VERSION_MISMATCH": "The installed Helm is not the version given with --helm-version.",
    "HELM_MAJOR_VERSION_MISMATCH": "--helm-major-version does not match the Helm program. Use "
    "the other number, or choose the program with --helm-executable.",
    "HELM_EXECUTABLE_CHANGED": "The Helm program changed during the run. Try again.",
    "UNSUPPORTED_EXECUTION_PLATFORM": "This command needs Linux or macOS.",
    "EXECUTION_TIMEOUT": "Helm took too long. Raise --timeout.",
    "OUTPUT_LIMIT": "Helm printed more than allowed. Raise --max-output-bytes.",
    "HELM_RENDER_FAILED_OUTPUT_WITHHELD": _HELM_FAILED,
    "HELM_RENDER_FAILED_DETAILS_WITHHELD": _HELM_FAILED,
    "HELM_DIAGNOSTICS_WITHHELD": "Helm printed a warning. Run 'helm template CHART' to read it.",
    "RENDER_COMPARISON_INCOMPLETE": _NOT_RENDERED,
    "COMPLETE_COMPATIBLE_RENDER_OBSERVATIONS_REQUIRED": _NOT_RENDERED,
    "COMPLETE_REPRODUCIBLE_RENDERING_REQUIRED": _NOT_RENDERED,
    "COMPLETE_IMPACT_OBSERVATIONS_REQUIRED": "Both sides must render first. Run "
    "'helm-valuetrace impact' with the same options to see what is wrong.",
    "COMPLETE_DIAGNOSTIC_EVALUATION_REQUIRED": "The rule could not be checked completely. Run "
    "'helm-valuetrace diagnose' with the same files to see why.",
    # Nothing to reduce or find
    "UNSUPPORTED_OR_AMBIGUOUS_CANDIDATE_SELECTION": "--candidate must name an on/off value "
    "that exists in the chart's values.yaml.",
    "EXPECTED_RESOURCE_IDENTITY_AMBIGUOUS": "More than one resource matches. Add --expect-name.",
    "EFFECTIVE_CHANGE_BUDGET_EXCEEDED": "The two configurations differ in more values than "
    "--max-changes allows. Raise it (16 at most) or compare closer configurations.",
    "AMBIGUOUS_SELECTED_FINDING": "The rule must be clean before and report exactly one problem "
    "after. Run 'helm-valuetrace diagnose' with the same files first.",
    "RENDER_CHANGE_WITHOUT_EFFECTIVE_VALUE_CHANGE": "The output changed although no value did. "
    + _UNSTABLE,
    "REFERENCE_NOT_RESOLVED_IN_BOTH_RENDERED_NAMESPACES": "A ConfigMap or Secret the workload "
    "uses is not created by this chart, so it cannot be checked.",
    "IMMUTABLE_CONFIGURATION_CHANGE_REQUIRES_SEPARATE_VERIFICATION": "An immutable ConfigMap or "
    "Secret changed. Kubernetes refuses that update: give it a new name.",
    # Helm's output, read as Kubernetes objects
    "AMBIGUOUS_YAML_MAPPING": "Helm's output has a mapping with a repeated key or a key that is "
    "not text, which Kubernetes reads differently from YAML tools. Check the templates.",
    "UNSUPPORTED_YAML_TAG": "Helm's output uses a YAML tag (such as !!binary) that this "
    "command does not compare.",
    "UNRECOGNIZED_MANIFEST_DOCUMENT": "A document in Helm's output is not a Kubernetes object "
    "(it is a list or plain text, not a mapping). Check the templates.",
    "INVALID_OR_UNSUPPORTED_MANIFEST_YAML": _MANIFEST_YAML,
    "INVALID_RESOURCE_IDENTITY": "A rendered object has no valid apiVersion, kind or "
    "metadata.name. Check the templates.",
    "UNSUPPORTED_RESOURCE_SCOPE": "A rendered object has a kind (with its apiVersion group) that "
    "is neither a built-in Kubernetes kind this command knows nor a CRD in the same output, so "
    "whether it is namespaced is unknown. Check the kind and apiVersion, or render the CRD too.",
    "CONFLICTING_RESOURCE_SCOPE": "Two CRDs in the output give the same kind different scopes "
    "(Namespaced and Cluster).",
    "INVALID_RESOURCE_NAMESPACE": "A cluster-wide object (such as a ClusterRole) has a "
    "metadata.namespace, or a namespace that is not text.",
    "DUPLICATE_RESOURCE_IDENTITY": "Two rendered objects have the same kind, namespace and "
    "name; Kubernetes would keep only one. Check the templates.",
}
for _text, _codes in (
    (
        _CHANGED,
        "INPUT_CHANGED_DURING_SNAPSHOT CAPTURED_INPUT_CHANGED PREPARED_INPUT_CHANGED "
        "CAPTURED_EXPERIMENT_INPUT_CHANGED RENDER_CONTEXT_CHANGED RENDER_CONTROL_MISMATCH "
        "RENDER_CONTROLS_OR_BASELINE_CHANGED RENDER_CONTROL_OR_BASELINE_CHANGED",
    ),
    (
        _LIMIT,
        "INPUT_LIMIT INPUT_FILE_LIMIT INPUT_SIZE_LIMIT INPUT_DEPTH_LIMIT RESOURCE_LIMIT "
        "COMPARISON_LIMIT MANIFEST_PROCESSING_LIMIT VALUE_PROCESSING_LIMIT IMPACT_GRAPH_LIMIT "
        "EXPERIMENT_EVIDENCE_LIMIT AUTOPSY_EVIDENCE_LIMIT DIAGNOSTIC_PROCESSING_LIMIT "
        "HELMIGNORE_LIMIT HELMIGNORE_MATCH_LIMIT",
    ),
    (
        _IGNORE_FILE,
        "INVALID_HELMIGNORE_PATTERN UNSUPPORTED_HELMIGNORE_PATTERN UNSUPPORTED_HELMIGNORE_ENCODING",
    ),
    (_FILE, "INPUT_CAPTURE_OR_RESOLUTION_FAILED UNSUPPORTED_INPUT_FILE"),
    (_LINK, "UNSUPPORTED_INPUT_SYMLINK"),
    (_UNSTABLE, "NON_REPRODUCIBLE_RENDERING BASELINE_NOT_REPRODUCIBLE CANDIDATE_NOT_REPRODUCIBLE"),
    (_BUDGET, "OVERALL_RENDER_BUDGET_EXHAUSTED SUBSET_EVALUATION_BUDGET_EXHAUSTED"),
    (_TIME, "OVERALL_EXECUTION_DEADLINE_EXHAUSTED"),
    (
        _NOT_PROVEN,
        "INCONSISTENT_PAIRED_OBSERVATION INCONSISTENT_SEMANTIC_FINGERPRINT "
        "SINGLE_EFFECTIVE_BOOLEAN_CHANGE_NOT_ESTABLISHED COMPLETE_AFTER_REPLAY_MISMATCH "
        "INTENDED_EFFECTIVE_SUBSET_NOT_ESTABLISHED INDEPENDENT_REDUCTION_NOT_REPRODUCED "
        "IDENTICAL_SUBSET_OBSERVATIONS_DISAGREE EMPTY_CHANGE_SET_MUST_NOT_REPRODUCE",
    ),
    (
        _SCOPE,
        "LOCAL_DEPENDENCIES_UNSUPPORTED_FOR_CONTROLLED_MUTATION "
        "UNSUPPORTED_SINGLE_VALUE_TRANSITION UNSUPPORTED_EFFECTIVE_VALUE_TRANSITION "
        "AMBIGUOUS_CHANGE_PROVENANCE UNSUPPORTED_OR_AMBIGUOUS_ENVIRONMENT_CONFIGURATION "
        "UNSUPPORTED_CONFIGURATION_DATA_REPRESENTATION UNSUPPORTED_SERVICE_SELECTOR "
        "ENV_FROM_EFFECTIVE_VARIABLES_NOT_ESTABLISHED UNSUPPORTED_DEPLOYMENT_POD_TEMPLATE",
    ),
    (
        _INTERNAL,
        "INVALID_ADAPTER_RESULT RENDER_CHECK_FAILED_DETAILS_WITHHELD "
        "IMPACT_FAILED_DETAILS_WITHHELD WHYNOT_FAILED_DETAILS_WITHHELD "
        "AUTOPSY_FAILED_DETAILS_WITHHELD INVALID_DIAGNOSTIC_INPUT_DETAILS_WITHHELD",
    ),
):
    STATUS_HELP.update(dict.fromkeys(_codes.split(), _text))


def explain_status(code: str, command: str | None = None) -> str:
    """Return the code with its explanation, ready to print.

    *command* is the command printing it ("render-check", "impact", ...): a sentence that
    tells the user to run that same command is left out (B14).
    """
    from .subcharts import LOCAL_DEPENDENCY_HINTS

    text = STATUS_HELP.get(code) or LOCAL_DEPENDENCY_HINTS.get(code) or _UNKNOWN_CODE
    if command:
        own = f"'helm-valuetrace {command}"
        sentences = [part for part in text.split(". ") if own not in part]
        if len(sentences) != len(text.split(". ")):
            unstable = text.startswith(("Rendering gives", "The output changed"))
            text = ". ".join(sentences).rstrip(".") + "."
            if command in _SAME_COMMAND and not unstable:
                text += " " + _SAME_COMMAND[command]
    return f"{code}\n  {text}"
