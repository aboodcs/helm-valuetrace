"""Plain data types describing one analysis run. No engine or UI imports."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

SET_KINDS = ("set", "set-string", "set-file", "set-json", "set-literal")


@dataclass(frozen=True)
class SetOption:
    """One Helm ``--set*`` style option, kept exactly as the user typed it."""

    kind: str
    raw: str

    def __post_init__(self) -> None:
        if self.kind not in SET_KINDS:
            raise ValueError(f"unknown set option kind: {self.kind!r}")

    @property
    def flag(self) -> str:
        return f"--{self.kind}"


@dataclass(frozen=True)
class RedactionPolicy:
    """Redaction is ON unless explicitly disabled at launch."""

    enabled: bool = True
    extra_patterns: tuple[str, ...] = ()
    extra_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class AnalysisRequest:
    """Everything needed to reproduce one analysis. Never contains resolved values."""

    chart: Path
    values_files: tuple[Path, ...] = ()
    set_options: tuple[SetOption, ...] = ()
    reference_values: Path | None = None
    deny_source: tuple[str, ...] = ()
    deny_cli_overrides: bool = False

    def with_files(self, files: tuple[Path, ...]) -> AnalysisRequest:
        return AnalysisRequest(
            self.chart,
            files,
            self.set_options,
            self.reference_values,
            self.deny_source,
            self.deny_cli_overrides,
        )

    def with_set_options(self, options: tuple[SetOption, ...]) -> AnalysisRequest:
        return AnalysisRequest(
            self.chart,
            self.values_files,
            options,
            self.reference_values,
            self.deny_source,
            self.deny_cli_overrides,
        )

    def describe(self) -> str:
        return f"{len(self.values_files)} file(s), {len(self.set_options)} set option(s)"

    def to_cli_args(self) -> list[str]:
        """Equivalent ``helm valuetrace`` arguments (used by parity tests)."""
        args = [str(self.chart)]
        for f in self.values_files:
            args += ["-f", str(f)]
        for opt in self.set_options:
            args += [opt.flag, opt.raw]
        if self.reference_values is not None:
            args += ["--reference-values", str(self.reference_values)]
        for pattern in self.deny_source:
            args += ["--deny-source", pattern]
        if self.deny_cli_overrides:
            args.append("--deny-cli-overrides")
        return args


def normalize_path(value: str | os.PathLike[str]) -> Path:
    """Expand ``~`` and make absolute without resolving symlinks."""
    return Path(os.path.abspath(os.path.expanduser(os.fspath(value))))
