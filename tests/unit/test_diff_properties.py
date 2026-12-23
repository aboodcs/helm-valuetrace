"""Deterministic adversarial properties, without additional test dependencies."""

from __future__ import annotations

import copy
import json
import os
import random
import re
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest
import yaml

from helm_valuetrace.analysis.secrets import REDACTED
from helm_valuetrace.core import trace_values
from helm_valuetrace.diff import compare_traces

# Merge: Line A's canonical renderer is models.canonical_path_text (diff only);
# models.path_text keeps Line B's trace output.
from helm_valuetrace.models import DiffChange
from helm_valuetrace.models import canonical_path_text as path_text
from helm_valuetrace.parsers.set_parser import _parse_key_path, parse_all_set_arguments

ROOT = Path(__file__).resolve().parents[2]
KEYS = ("plain", "literal.dot", "bracket[0]", "comma,equals=", "back\\slash", "日本語", "emoji🔥")


def tree(rng, depth=0):
    scalars = (None, False, True, 0, 1, 1.0, -2.5, "", "text", "مرحبا", "line\nnext")
    choice = rng.randrange(5) if depth < 3 else 0
    if choice == 1:
        return {key: tree(rng, depth + 1) for key in rng.sample(KEYS, rng.randrange(4))}
    if choice == 2:
        return [tree(rng, depth + 1) for _ in range(rng.randrange(4))]
    return rng.choice(scalars)


def resolved(values, source="values.yaml", overrides=(), setters=()):
    return trace_values(
        values,
        source,
        {},
        overrides,
        extra_set_entries=parse_all_set_arguments(set_args=list(setters)),
        helm_major_version=3,
    )


@pytest.mark.parametrize("seed", range(20))
def test_seeded_tree_identity_order_types_and_atomic_arrays(seed):
    rng = random.Random(20261010 + seed)
    for _ in range(10):
        values = {key: tree(rng) for key in rng.sample(KEYS, rng.randrange(1, len(KEYS) + 1))}
        before = resolved(values)
        reordered = dict(reversed(list(values.items())))
        assert compare_traces(before, resolved(reordered)).entries == ()
        after_values = {**values, "transition": rng.choice((True, 1, 1.0, None, [], {}))}
        after = resolved(after_values)
        report = compare_traces(before, after)
        assert report.to_dict() == compare_traces(before, after).to_dict()
        assert report.to_dict() == compare_traces(resolved(reordered), after).to_dict()
        assert [entry.key for entry in report.entries] == sorted(
            entry.key for entry in report.entries
        )
        assert all(_parse_key_path(entry.key) == entry.path for entry in report.entries)
        assert report.to_dict()["summary"]["changed_paths"] == len(report.entries)
        # Changing a nested element must yield exactly one array entry.
        left, right = resolved({"items": [values, True]}), resolved({"items": [values, 1]})
        atomic = compare_traces(left, right).entries
        assert len(atomic) == 1 and atomic[0].path == ("items",)
        assert atomic[0].changes == (DiffChange.MODIFIED,)


@pytest.mark.parametrize("seed", range(12))
def test_seeded_contributor_order_event_ids_and_source_only_changes(seed):
    rng = random.Random(9137 + seed)
    layers = [({"ports": [80, 443]}, f"layer-{i}.yaml", {}) for i in range(rng.randrange(1, 12))]
    before = resolved({}, overrides=layers, setters=["ports[0]=80"])
    after = copy.deepcopy(before)
    rng.shuffle(after.history.contributors[("ports",)])
    after.history.contributors[("ports",)] *= 2
    assert compare_traces(before, after).entries == ()
    # Add discarded history: final source identities stay the same across new event IDs.
    discarded = [({"ports": [0]}, "discarded.yaml", {})]
    assert (
        compare_traces(
            before, resolved({}, overrides=discarded + layers, setters=["ports[0]=80"])
        ).entries
        == ()
    )
    renamed = [*layers[:-1], (layers[-1][0], "renamed.yaml", {})]
    change = compare_traces(
        before, resolved({}, overrides=renamed, setters=["ports[0]=80"])
    ).entries
    assert len(change) == 1
    assert change[0].changes == (DiffChange.CONTRIBUTING_SOURCES_CHANGED,)


@pytest.mark.parametrize("seed", range(12))
def test_seeded_secret_history_filtering_and_all_model_serializations(seed):
    rng = random.Random(4201 + seed)
    old, new, historical = [f"CANARY_{seed}_{rng.getrandbits(96):024x}" for _ in range(3)]
    source = f"prod-{historical}.yaml"
    before = resolved(
        {"password": historical, "items": [{"token": old, "plain": 1}]},
        overrides=[({"password": old, "public": f"copy-{historical}"}, source, {})],
    )
    after = resolved(
        {"password": historical, "items": [{"token": new, "plain": 2}]},
        overrides=[({"password": new, "public": f"copy-{historical}"}, source, {})],
    )
    for selectors in ((), (("items", 0, "token"),), (("password",),), (("public",),)):
        result = compare_traces(before, after, selected_paths=selectors)
        document = result.to_dict()
        exposed = (
            repr(result) + repr(asdict(result)) + json.dumps(document) + yaml.safe_dump(document)
        )
        assert all(secret not in exposed for secret in (old, new, historical))
        assert all("history" not in asdict(entry.before) for entry in result.entries)
        if selectors == (("password",),):
            assert result.entries[0].before.value == result.entries[0].after.value == REDACTED
            assert DiffChange.MODIFIED in result.entries[0].changes
        if selectors == (("public",),):
            assert result.entries == ()  # overwritten history does not change effective values


@pytest.mark.parametrize(
    "path", [("a.b",), ("a", "b"), ("a[0]",), ("a", 0), ("a\\b", "日本語"), ("a=b,c",)]
)
def test_canonical_identity_round_trips(path):
    assert _parse_key_path(path_text(path)) == path


def test_secret_literals_never_enter_the_global_regex_cache():
    secret = "CANARY_REGEX_CACHE_893e62"
    compare_traces(resolved({"password": secret}), resolved({"password": secret + "x"}))
    assert secret not in repr(re._cache)


@pytest.mark.parametrize(
    "message,expected",
    [("ababa", REDACTED), ("xxababayy", f"xx{REDACTED}yy"), ("a" * 5000, REDACTED)],
)
def test_overlapping_and_excessive_secret_occurrences_are_bounded(message, expected):
    secret = "a" if len(message) == 5000 else "aba"
    before = resolved({"password": secret, "message": "old"})
    after = resolved({"password": secret, "message": message})
    result = compare_traces(before, after)
    assert result.entries[0].after.value == expected
    assert secret not in result.entries[0].after.value.replace(REDACTED, "")


def test_megabyte_secret_comparison_has_bounded_memory_and_cpu():
    pytest.importorskip("resource")
    code = """
import json, resource
resource.setrlimit(resource.RLIMIT_AS, (256*1024**2, 256*1024**2))
resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
from helm_valuetrace.diff import compare_traces
from helm_valuetrace.models import TraceResult
secret = 'CANARY_LARGE_e41a_' + 'x'*1024**2
result = compare_traces(TraceResult({'password':secret, 'message':'old'}, {}),
                        TraceResult({'password':secret+'y', 'message':'copy-'+secret}, {}))
doc = result.to_dict()
assert secret not in json.dumps(doc) + repr(result)
assert doc['summary']['changed_paths'] == 2
assert all('MODIFIED' in entry['changes'] for entry in doc['changes'])
print('bounded comparison passed')
"""
    completed = subprocess.run(
        [sys.executable, "-c", code],
        env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "bounded comparison passed"


def test_sensitivity_cache_is_per_comparison_and_policy():
    before, after = resolved({"custom": "old"}), resolved({"custom": "new"})
    protected = compare_traces(before, after, redact_patterns=["custom"])
    public = compare_traces(before, after)
    assert protected.entries[0].before.value == REDACTED
    assert public.entries[0].before.value == "old"


# Booleans are left out: B10 never treats a boolean as a secret (a switch, not a value).
@pytest.mark.parametrize("secret", [927481763201, 927481.763201, None])
def test_known_nonstring_secrets_cannot_leak_through_public_nested_values(secret):
    before = resolved({"password": secret, "items": [{"copied": secret}], "scalar_copy": secret})
    after = resolved({"password": secret, "items": [{"copied": "public"}], "scalar_copy": "public"})
    result = compare_traces(before, after)
    entries = {entry.key: entry for entry in result.entries}
    assert entries["items"].before.value == [{"copied": REDACTED}]
    assert entries["scalar_copy"].before.value == REDACTED
    assert entries["items"].sensitive and entries["scalar_copy"].sensitive
    assert entries["scalar_copy"].before.value_type != entries["scalar_copy"].after.value_type
    assert DiffChange.MODIFIED in entries["items"].changes
    if type(secret) in (int, float):
        assert str(secret) not in (
            repr(result)
            + repr(asdict(result))
            + json.dumps(result.to_dict())
            + yaml.safe_dump(result.to_dict())
        )
