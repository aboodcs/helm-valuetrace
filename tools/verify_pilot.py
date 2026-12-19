#!/usr/bin/env python3
"""Verify the transferred pilot using only stdlib, bundled wheels and local Helm.

Run from a bundle containing BUILD-INFO.json, SHA256SUMS, dist/ and wheelhouse/.
Creates one NEW work directory outside the bundle and retains normalized receipts.
Never installs globally, contacts package indexes or modifies bundled inputs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path


def verify_checksums(bundle: Path) -> int:
    """Check every payload file; reject traversal, links, duplicates and extras."""
    expected = {}
    for line in (bundle / "SHA256SUMS").read_text().splitlines():
        digest, separator, relative = line.partition("  ")
        path = Path(relative)
        if (
            not separator
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
            or not relative
            or path.is_absolute()
            or ".." in path.parts
            or path.as_posix() != relative
            or relative in expected
            or relative == "SHA256SUMS"
        ):
            raise ValueError("Invalid checksum inventory")
        expected[relative] = digest
    actual = {}
    for path in bundle.rglob("*"):
        if path.is_symlink():
            raise ValueError("Bundle symlinks are unsupported")
        if path.is_file() and path.relative_to(bundle).as_posix() != "SHA256SUMS":
            actual[path.relative_to(bundle).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    if not expected or actual != expected:
        raise ValueError("Bundle checksums or file inventory differ")
    return len(actual)


def verify(bundle: Path, work: Path) -> dict:
    count = verify_checksums(bundle)
    identity = json.loads((bundle / "BUILD-INFO.json").read_text())
    if (
        sys.version_info[:2] != (3, 12)
        or platform.system() != "Linux"
        or platform.machine() != "x86_64"
    ):
        raise ValueError("This offline kit was tested only on CPython 3.12 Linux x86_64")
    helm = shutil.which("helm")
    if not helm:
        raise ValueError("A trusted local Helm 4.3.0 executable is required")
    helm = str(Path(helm).resolve())
    work = work.resolve()
    if work.is_relative_to(bundle) or bundle.is_relative_to(work):
        raise ValueError("Choose a separate new work directory outside the bundle")
    work.mkdir(mode=0o700, parents=False, exist_ok=False)
    home = work / "home"
    home.mkdir(mode=0o700)
    temporary = work / "tmp"
    temporary.mkdir(mode=0o700)
    env = {
        "PATH": str(Path(helm).parent) + os.pathsep + os.defpath,
        "HOME": str(home),
        "TMPDIR": str(temporary),
        "LANG": "C.UTF-8",
        "PYTHONNOUSERSITE": "1",
        "PIP_NO_INDEX": "1",
        "PIP_FIND_LINKS": str(bundle / "wheelhouse"),
        "PIP_CONFIG_FILE": os.devnull,
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_NO_CACHE_DIR": "1",
        "HELM_DATA_HOME": str(work / "helm/data"),
        "HELM_CONFIG_HOME": str(work / "helm/config"),
        "HELM_CACHE_HOME": str(work / "helm/cache"),
        "HELM_PLUGINS": str(work / "helm/data/plugins"),
        "KUBECONFIG": str(work / "empty-kubeconfig"),
        "PYTHON_BIN": sys.executable,
    }
    Path(env["KUBECONFIG"]).write_text(
        "apiVersion: v1\nkind: Config\nclusters: []\ncontexts: []\nusers: []\n"
    )
    Path(env["KUBECONFIG"]).chmod(0o600)
    records = []

    def normalize(text):
        return text.replace(str(bundle), "<BUNDLE>").replace(str(work), "<WORK>")

    def run(label, argv, *, cwd=work, expected=0):
        process = subprocess.run(
            [str(arg) for arg in argv],
            cwd=cwd,
            env=env,
            text=True,
            capture_output=True,
            check=False,
            timeout=240,
        )
        (work / f"{label}.stdout").write_text(normalize(process.stdout))
        (work / f"{label}.stderr").write_text(normalize(process.stderr))
        records.append(
            {
                "label": label,
                "argv": [normalize(str(a)) for a in argv],
                "cwd": normalize(str(cwd)),
                "expected_exit": expected,
                "actual_exit": process.returncode,
            }
        )
        (work / "commands.json").write_text(json.dumps(records, indent=2) + "\n")
        if process.returncode != expected:
            raise ValueError(f"Step {label} failed; review local normalized receipts")
        return process.stdout

    helm_version = run("helm-version", [helm, "version", "--short"]).strip()
    if not helm_version.startswith("v4.3.0+") and helm_version != "v4.3.0":
        raise ValueError("This handoff verifier requires Helm 4.3.0")
    venv = work / "venv"
    run("venv-create", [sys.executable, "-m", "venv", venv])
    python = venv / "bin/python"
    cli = venv / "bin/helm-valuetrace"
    wheel = bundle / "dist" / f"helm_valuetrace-{identity['python_version']}-py3-none-any.whl"
    run(
        "install",
        [
            python,
            "-m",
            "pip",
            "install",
            "--no-index",
            "--find-links",
            bundle / "wheelhouse",
            wheel,
        ],
    )
    run("pip-check", [python, "-m", "pip", "check"])
    run(
        "installed-imports",
        [
            python,
            "-I",
            "-c",
            """import importlib, pathlib, pkgutil, sys
import helm_valuetrace
prefix = pathlib.Path(sys.prefix).resolve()
modules = [helm_valuetrace]
for item in pkgutil.walk_packages(helm_valuetrace.__path__, helm_valuetrace.__name__ + '.'):
    modules.append(importlib.import_module(item.name))
assert all(pathlib.Path(m.__file__).resolve().is_relative_to(prefix) for m in modules)
print('Installed modules:', len(modules))
print('Version:', helm_valuetrace.__version__)
""",
        ],
    )
    version = run("version", [cli, "--version"]).strip()
    if version != "Helm ValueTrace " + identity["python_version"]:
        raise ValueError("Installed console version differs from build identity")
    for command in ("root", "render-check", "impact", "diagnose", "whynot", "autopsy"):
        prefix = [cli] + ([] if command == "root" else [command])
        run("help-" + command, prefix + ["--help"])
        run("usage-" + command, prefix + ["--pilot-invalid-argument"], expected=1)
    example = work / "example"
    shutil.copytree(bundle / "examples/investigation", example)
    baseline = {
        p.relative_to(example).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in example.rglob("*")
        if p.is_file()
    }
    run("explain", [cli, "./chart", "-f", "before.yaml", "--explain", "serviceTarget"], cwd=example)
    pair = [
        "./chart",
        "--before-values",
        "before.yaml",
        "--after-values",
        "after-release.yaml",
        "--helm-major-version",
        "4",
    ]
    commands = {
        "trace": ["./chart", "-f", "before.yaml"],
        "render-check": ["render-check", "./chart", "-f", "before.yaml"],
        "impact": [
            "impact",
            "./chart",
            "--before-values",
            "before.yaml",
            "--after-values",
            "after-selector.yaml",
            "--helm-major-version",
            "4",
        ],
        "diagnose": ["diagnose", *pair],
        "whynot": [
            "whynot",
            "./chart",
            "-f",
            "before.yaml",
            "--expect-kind",
            "Ingress",
            "--helm-major-version",
            "4",
        ],
        "autopsy": ["autopsy", *pair, "--rule", "SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH"],
    }
    reports = {}
    for name, argv in commands.items():
        run(name + "-human", [cli, *argv], cwd=example)
        reports[name] = json.loads(
            run(name + "-json", [cli, *argv, "--output", "json"], cwd=example)
        )
    if not (
        len(reports["trace"]["values"]) == 10
        and reports["render-check"]["status"] == "NO_DIFFERENCES_OBSERVED"
        and reports["impact"]["classification"] == "VERIFIED"
        and reports["diagnose"]["counts"]["findings"] == 1
        and reports["diagnose"]["findings"][0]["rule_id"]
        == "SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH"
        and reports["whynot"]["status"] == "WITNESS_FOUND"
        and reports["autopsy"]["status"] == "MINIMIZED_1MINIMAL"
        and reports["autopsy"]["counts"]["retained_changes"] == 1
    ):
        raise ValueError("Sample workflow outcomes differ from the handoff contract")
    # The checksum-verified archive must contain only regular files/directories.
    archive_path = bundle / "dist" / f"helm_valuetrace-{identity['python_version']}.tar.gz"
    extracted = work / "plugin-source"
    extracted.mkdir(mode=0o700)
    with tarfile.open(archive_path) as archive:
        if any(not (m.isfile() or m.isdir()) for m in archive):
            raise ValueError("Unsupported source archive member")
        archive.extractall(extracted, filter="data")
    source = extracted / f"helm_valuetrace-{identity['python_version']}"
    run("plugin-install", [helm, "plugin", "install", source])
    listing = run("plugin-list", [helm, "plugin", "list"])
    if "valuetrace" not in listing or identity["plugin_version"] not in listing:
        raise ValueError("Plugin discovery/version differs from the build identity")
    run("plugin-help", [helm, "valuetrace", "--help"])
    run("plugin-version", [helm, "valuetrace", "--version"])
    plugin_report = json.loads(
        run(
            "plugin-impact",
            [helm, "valuetrace", *commands["impact"], "--output", "json"],
            cwd=example,
        )
    )
    if plugin_report["classification"] != "VERIFIED":
        raise ValueError("Plugin dispatch did not reproduce the impact observation")
    run("plugin-uninstall", [helm, "plugin", "uninstall", "valuetrace"])
    if "valuetrace" in run("plugin-list-after", [helm, "plugin", "list"]):
        raise ValueError("Plugin remained installed")
    run("console-uninstall", [python, "-m", "pip", "uninstall", "-y", "helm-valuetrace"])
    if cli.exists():
        raise ValueError("Console entrypoint remained after uninstall")
    run(
        "import-after-uninstall",
        [
            python,
            "-I",
            "-c",
            "import importlib.util; assert importlib.util.find_spec('helm_valuetrace') is None",
        ],
    )
    if baseline != {
        p.relative_to(example).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in example.rglob("*")
        if p.is_file()
    }:
        raise ValueError("Example inputs changed")
    if list(temporary.iterdir()) or list(source.glob(".venv-install.*")):
        raise ValueError("Analysis/installer temporary files remain")
    verify_checksums(bundle)
    summary = {
        "schema_version": "valuetrace.pilot-verification/v1",
        "status": "PASS",
        "build_id": identity["build_id"],
        "python": platform.python_version(),
        "helm": helm_version,
        "payload_files_verified": count,
        "commands": len(records),
        "outcomes": {
            name: report.get("status", report.get("classification", "TRACE_COMPLETED"))
            for name, report in reports.items()
        },
        "autopsy_counts": reports["autopsy"]["counts"],
        "whynot_counts": reports["whynot"]["counts"],
        "external_user_validation": False,
    }
    (work / "RESULTS.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--work-dir",
        required=True,
        type=Path,
        help="New directory outside the bundle; parent must exist",
    )
    args = parser.parse_args(argv)
    try:
        result = verify(Path(__file__).resolve().parent, args.work_dir)
    except (OSError, ValueError, KeyError, tarfile.TarError, subprocess.SubprocessError):
        print(
            "Pilot verification failed; review local receipts. "
            "No global installation was requested.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
