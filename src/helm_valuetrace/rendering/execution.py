"""POSIX process containment: bounded pipes and deadlines, not an OS sandbox."""

from __future__ import annotations

import contextlib
import os
import selectors
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .contracts import ExecutionLimits, RenderFailure


@dataclass(frozen=True, repr=False)
class ProcessSpec:
    argv: tuple[str, ...]
    cwd: Path
    environment: dict[str, str]


@dataclass(frozen=True)
class ExecutionResult:
    returncode: int
    stdout: bytes = field(default=b"", repr=False)
    had_stderr: bool = False


class Executor(Protocol):
    def __call__(self, spec: ProcessSpec, limits: ExecutionLimits) -> ExecutionResult: ...


def execute(spec: ProcessSpec, limits: ExecutionLimits) -> ExecutionResult:
    if os.name != "posix":
        raise RenderFailure("UNSUPPORTED_EXECUTION_PLATFORM")
    try:
        process = subprocess.Popen(
            spec.argv,
            cwd=spec.cwd,
            env=spec.environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            shell=False,
        )
    except OSError:
        raise RenderFailure("HELM_EXECUTION_UNAVAILABLE") from None
    deadline = time.monotonic() + limits.timeout_seconds
    size = 0
    output = bytearray()
    had_stderr = False
    try:
        with selectors.DefaultSelector() as selector:
            for stream in (process.stdout, process.stderr):
                selector.register(stream, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RenderFailure("EXECUTION_TIMEOUT")
                for key, _event in selector.select(min(remaining, 0.05)):
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    size += len(chunk)
                    if size > limits.max_output_bytes:
                        raise RenderFailure("OUTPUT_LIMIT")
                    if key.fileobj is process.stdout:
                        output.extend(chunk)
                    else:
                        had_stderr = True  # Discard content, even on successful execution.
            try:
                process.wait(timeout=max(0.001, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise RenderFailure("EXECUTION_TIMEOUT") from None
        return ExecutionResult(process.returncode, bytes(output), had_stderr)
    finally:
        # Kill descendants too, including a child holding pipes after Helm exits.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        process.stdout.close()
        process.stderr.close()
