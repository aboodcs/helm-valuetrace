"""Local Helm adapter. Snapshot data, never inherit credentials or fetch dependencies."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from helm_valuetrace.fileio import InputReadError

from .contracts import (
    RENDER_LIMITATIONS,
    ExecutionLimits,
    RenderFailure,
    RenderRequest,
    RenderResult,
    RenderStatus,
    render_context,
    validate_execution_limits,
)
from .execution import Executor, ProcessSpec, execute
from .inputs import InputSnapshot as _Snapshot
from .semantic import SemanticEngine

LIMITATIONS = RENDER_LIMITATIONS[1:]
_FLAGS = {"--set", "--set-string", "--set-json", "--set-literal"}
_VERSION = re.compile(r"v?[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?")


def _validate_request(request: RenderRequest) -> None:
    limits = request.limits
    validate_execution_limits(limits)
    if (
        not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,51}[a-z0-9])?", request.release_name)
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", request.namespace)
        or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", request.kube_version)
        or type(request.is_upgrade) is not bool
        or len(request.api_versions) > 256
        or any(not re.fullmatch(r"[A-Za-z0-9./-]{1,200}", a) for a in request.api_versions)
    ):
        raise RenderFailure("INVALID_RENDER_CONTEXT")
    if request.expected_helm_version and not _VERSION.fullmatch(request.expected_helm_version):
        raise RenderFailure("INVALID_HELM_VERSION_SELECTION")
    if len(request.values_files) + len(request.overrides) > limits.max_files:
        raise RenderFailure("INPUT_LIMIT")
    for override in request.overrides:
        if override.flag not in _FLAGS:
            raise RenderFailure("UNSUPPORTED_HELM_OVERRIDE")
        if "\0" in override.value or "=" not in override.value:
            raise RenderFailure("INVALID_HELM_OVERRIDE")


def _environment(root: Path) -> dict[str, str]:
    # An allowlist, not a copy of os.environ. In particular no KUBE*, AWS*,
    # proxy credentials, Helm plugin paths, or caller XDG/HOME discovery.
    env = {
        "PATH": os.defpath,
        "HOME": str(root / "home"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "TMPDIR": str(root / "tmp"),
        "KUBECONFIG": str(root / "kubeconfig"),
    }
    for name in ("HOME", "TMPDIR"):
        Path(env[name]).mkdir()
    (root / "kubeconfig").write_text("apiVersion: v1\nkind: Config\nclusters: []\ncontexts: []\n")
    for name in (
        "HELM_CACHE_HOME",
        "HELM_CONFIG_HOME",
        "HELM_DATA_HOME",
        "HELM_PLUGINS",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
    ):
        path = root / name.lower()
        path.mkdir()
        env[name] = str(path)
    for name in ("HELM_REGISTRY_CONFIG", "HELM_REPOSITORY_CONFIG", "HELM_REPOSITORY_CACHE"):
        env[name] = str(root / name.lower())
    return env


def _executable_stamp(executable: str) -> tuple[int, ...]:
    value = Path(executable).stat()
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


@dataclass(repr=False)
class _HelmSession:
    request: RenderRequest
    spec: ProcessSpec
    version: str
    executor: Executor
    semantics: SemanticEngine
    executable_stamp: tuple[int, ...]
    snapshot: _Snapshot
    input_roots: tuple[Path, ...]
    input_signature: tuple

    def _verify_inputs(self):
        try:
            if self.snapshot.signature(self.input_roots) == self.input_signature:
                return
        except (OSError, RenderFailure):
            pass
        raise RenderFailure("PREPARED_INPUT_CHANGED")

    def render(self) -> RenderResult:
        context = render_context(self.request)
        try:
            self._verify_inputs()
            if _executable_stamp(self.spec.argv[0]) != self.executable_stamp:
                raise RenderFailure("HELM_EXECUTABLE_CHANGED")
            execution = self.executor(self.spec, self.request.limits)
            self._verify_inputs()
            if _executable_stamp(self.spec.argv[0]) != self.executable_stamp:
                raise RenderFailure("HELM_EXECUTABLE_CHANGED")
            if execution.returncode:
                raise RenderFailure("HELM_RENDER_FAILED_OUTPUT_WITHHELD")
            resources = self.semantics.parse(
                execution.stdout, self.request.namespace, self.request.limits
            )
            return RenderResult(
                status=RenderStatus.SUCCESS,
                resources=resources,
                fingerprint=self.semantics.fingerprint(resources),
                diagnostics=("HELM_DIAGNOSTICS_WITHHELD",) if execution.had_stderr else (),
                helm_version=self.version,
                context=context,
                complete=True,
                limitations=LIMITATIONS,
            )
        except Exception as exc:
            code = (
                str(exc)
                if isinstance(exc, RenderFailure)
                else "HELM_RENDER_FAILED_DETAILS_WITHHELD"
            )
            return RenderResult(
                status=RenderStatus.FAILED,
                diagnostics=(code,),
                helm_version=self.version,
                context=context,
                limitations=LIMITATIONS,
            )


class HelmCliRenderer:
    def __init__(self, executor: Executor = execute, semantics: SemanticEngine | None = None):
        self.executor = executor
        self.semantics = semantics or SemanticEngine()

    @contextmanager
    def prepare(self, request: RenderRequest) -> Iterator[_HelmSession]:
        request = replace(
            request,
            values_files=tuple(request.values_files),
            overrides=tuple(request.overrides),
            api_versions=tuple(request.api_versions),
        )
        _validate_request(request)
        if os.name != "posix":
            raise RenderFailure("UNSUPPORTED_EXECUTION_PLATFORM")
        executable = shutil.which(request.helm_executable)
        if not executable:
            raise RenderFailure("HELM_EXECUTION_UNAVAILABLE")
        executable = str(Path(executable).resolve())
        try:
            stamp = _executable_stamp(executable)
            with tempfile.TemporaryDirectory(prefix="valuetrace-render-") as temporary:
                root = Path(temporary)
                snapshot = _Snapshot(request.limits)
                snapshot.chart(request.chart.absolute(), root / "chart")
                input_roots = [root / "chart"]
                if not (root / "chart/Chart.yaml").is_file():
                    raise RenderFailure("INVALID_LOCAL_CHART")
                argv = [
                    executable,
                    "template",
                    request.release_name,
                    str(root / "chart"),
                    "--namespace",
                    request.namespace,
                    "--kube-version",
                    request.kube_version,
                    "--dry-run=client",
                    "--include-crds",
                    "--skip-schema-validation",
                ]
                for index, path in enumerate(request.values_files):
                    staged = root / f"values-{index}.yaml"
                    snapshot.file(path.absolute(), staged)
                    input_roots.append(staged)
                    argv.extend(("--values", str(staged)))
                for override in request.overrides:
                    snapshot.size += len(override.value.encode("utf-8"))
                    if snapshot.size > request.limits.max_input_bytes:
                        raise RenderFailure("INPUT_SIZE_LIMIT")
                    # Equals form prevents a value beginning '--' becoming a Helm flag.
                    argv.append(override.flag + "=" + override.value)
                for api in request.api_versions:
                    argv.extend(("--api-versions", api))
                if request.is_upgrade:
                    argv.append("--is-upgrade")
                env = _environment(root)
                signature = snapshot.signature(tuple(input_roots))
                version_result = self.executor(
                    ProcessSpec((executable, "version", "--template", "{{.Version}}"), root, env),
                    ExecutionLimits(
                        timeout_seconds=min(5, request.limits.timeout_seconds),
                        max_output_bytes=min(4096, request.limits.max_output_bytes),
                    ),
                )
                version = version_result.stdout.decode("ascii").strip()
                if version_result.returncode or not _VERSION.fullmatch(version):
                    raise RenderFailure("HELM_VERSION_UNAVAILABLE")
                major, minor, _patch = (
                    int(v) for v in version.lstrip("v").split("-", 1)[0].split("+", 1)[0].split(".")
                )
                if major not in (3, 4) or (major == 3 and minor < 16):
                    raise RenderFailure("INCOMPATIBLE_HELM_VERSION")
                if request.expected_helm_version and (
                    version.lstrip("v") != request.expected_helm_version.lstrip("v")
                ):
                    raise RenderFailure("HELM_VERSION_MISMATCH")
                yield _HelmSession(
                    request,
                    ProcessSpec(tuple(argv), root, env),
                    version,
                    self.executor,
                    self.semantics,
                    stamp,
                    snapshot,
                    tuple(input_roots),
                    signature,
                )
        except (OSError, UnicodeError, InputReadError):
            raise RenderFailure("LOCAL_INPUT_OR_EXECUTABLE_UNAVAILABLE") from None
