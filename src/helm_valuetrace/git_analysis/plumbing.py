"""Bounded raw-object protocol. Git runs with inherited OS limits, no checkout/filter mode."""

from __future__ import annotations

import hashlib
import os
import selectors
import signal
import subprocess
import time

from helm_valuetrace.snapshot_analysis import AnalysisOutcome

from .models import GitAnalysisError, limit, oid_valid


class ObjectReader:
    def __init__(self, repository, binary, budget, deadline):
        self.repository = repository
        self.budget = budget
        self.deadline = deadline
        self.cache = {}
        self.buffer = bytearray()
        self.diagnostics = bytearray()
        self.closed = False
        self.process = subprocess.Popen(
            [*repository.arguments(binary), "cat-file", "--batch-command"],
            cwd=repository.private,
            env=repository.environment(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            pass_fds=(repository.objects_fd,),
        )
        self.selector = selectors.DefaultSelector()
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            os.set_blocking(stream.fileno(), False)
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        self.selector.register(self.process.stderr, selectors.EVENT_READ)

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.selector.close()
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            stream.close()

    def _events(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            limit("GIT_PREPARATION_TIME_LIMIT")
        events = self.selector.select(remaining)
        if not events:
            limit("GIT_PREPARATION_TIME_LIMIT")
        return events

    def _failure(self):
        try:
            code = self.process.wait(timeout=max(0.001, min(0.1, self.deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            code = self.process.poll()
        memory = bytes(self.diagnostics).lower()
        if code in (-signal.SIGKILL, -signal.SIGXCPU) or any(
            marker in memory
            for marker in (
                b"out of memory",
                b"cannot allocate memory",
                b"mmap failed",
                b"resource temporarily unavailable",
                b"no space left on device",
            )
        ):
            limit("GIT_PROCESS_RESOURCE_LIMIT")
        if b"unknown option" in memory:
            raise GitAnalysisError("GIT_RUNTIME_UNSUPPORTED", AnalysisOutcome.INTERNAL_ERROR)
        raise GitAnalysisError("INVALID_GIT_OBJECT")

    def _pump(self):
        for key, _event in self._events():
            if key.fileobj is self.process.stdin:
                continue
            maximum = 65536 - len(self.buffer) if key.fileobj is self.process.stdout else 65536
            chunk = os.read(key.fileobj.fileno(), maximum)
            if key.fileobj is self.process.stderr:
                self.diagnostics.extend(chunk[: max(0, 4096 - len(self.diagnostics))])
                if not chunk:
                    self.selector.unregister(key.fileobj)
            elif not chunk:
                self.selector.unregister(key.fileobj)
                # Drain ready stderr before classification; never expose it.
                while True:
                    try:
                        diagnostic = os.read(self.process.stderr.fileno(), 4096)
                    except BlockingIOError:
                        break
                    if not diagnostic:
                        break
                    self.diagnostics.extend(diagnostic[: max(0, 4096 - len(self.diagnostics))])
                self._failure()
            else:
                self.buffer.extend(chunk)
        if len(self.buffer) > 65536:
            raise GitAnalysisError("INVALID_GIT_PROTOCOL")

    def _send(self, command, oid):
        if not oid_valid(oid, self.repository.object_format):
            raise GitAnalysisError("INVALID_GIT_OBJECT_ID")
        data = (command + " " + oid + "\n").encode("ascii")
        self.selector.register(self.process.stdin, selectors.EVENT_WRITE)
        try:
            offset = 0
            while offset < len(data):
                for key, _event in self._events():
                    if key.fileobj is self.process.stdin:
                        try:
                            offset += os.write(key.fileobj.fileno(), data[offset:])
                        except BrokenPipeError:
                            self._failure()
                    elif key.fileobj is self.process.stderr:
                        chunk = os.read(key.fileobj.fileno(), 65536)
                        self.diagnostics.extend(chunk[: max(0, 4096 - len(self.diagnostics))])
                        if not chunk:
                            self.selector.unregister(key.fileobj)
        finally:
            self.selector.unregister(self.process.stdin)

    def _line(self):
        while b"\n" not in self.buffer:
            if len(self.buffer) > 256:
                raise GitAnalysisError("INVALID_GIT_PROTOCOL")
            self._pump()
        index = self.buffer.index(b"\n")
        if index > 256:
            raise GitAnalysisError("INVALID_GIT_PROTOCOL")
        line = bytes(self.buffer[:index])
        del self.buffer[: index + 1]
        return line

    def _header(self, oid):
        line = self._line()
        if line == oid.encode("ascii") + b" missing":
            raise GitAnalysisError("MISSING_GIT_OBJECT")
        fields = line.split(b" ")
        if (
            len(fields) != 3
            or fields[0] != oid.encode("ascii")
            or fields[1] not in (b"blob", b"tree", b"commit", b"tag")
            or not fields[2].isdigit()
            or len(fields[2]) > 20
        ):
            raise GitAnalysisError("INVALID_GIT_PROTOCOL")
        return fields[1].decode("ascii"), int(fields[2])

    def info(self, oid):
        if oid not in self.cache:
            self.budget.object()
            self._send("info", oid)
            self.cache[oid] = self._header(oid)
        return self.cache[oid]

    def read(self, oid, kind, maximum, output=None):
        info = self.info(oid)
        if info[0] != kind:
            raise GitAnalysisError("INVALID_GIT_OBJECT_TYPE")
        if info[1] > maximum:
            limit(
                {
                    "commit": "GIT_COMMIT_BYTES_LIMIT",
                    "tree": "GIT_TREE_BYTES_LIMIT",
                    "blob": "GIT_BLOB_BYTES_LIMIT",
                }[kind]
            )
        self._send("contents", oid)
        if self._header(oid) != info:
            raise GitAnalysisError("GIT_OBJECT_MUTATED")
        digest = hashlib.new(self.repository.object_format, usedforsecurity=False)
        digest.update(f"{kind} {info[1]}\0".encode("ascii"))
        remaining = info[1]
        data = bytearray() if output is None else None
        while remaining:
            if not self.buffer:
                self._pump()
            size = min(remaining, len(self.buffer))
            chunk = bytes(self.buffer[:size])
            del self.buffer[:size]
            digest.update(chunk)
            if output is None:
                data.extend(chunk)
            else:
                output.write(chunk)
            remaining -= size
        if not self.buffer:
            self._pump()
        if self.buffer[:1] != b"\n":
            raise GitAnalysisError("INVALID_GIT_PROTOCOL")
        del self.buffer[:1]
        if digest.hexdigest() != oid:
            raise GitAnalysisError("GIT_OBJECT_HASH_MISMATCH")
        return bytes(data) if data is not None else None


def commit_tree(reader, commit):
    data = reader.read(commit, "commit", reader.budget.preparation.max_commit_bytes)
    headers, separator, _message = data.partition(b"\n\n")
    lines = headers.split(b"\n")
    if not separator or not lines or b"\0" in data:
        raise GitAnalysisError("INVALID_GIT_COMMIT")
    first = lines[0]
    try:
        tree = first[5:].decode("ascii") if first.startswith(b"tree ") else ""
    except UnicodeError:
        raise GitAnalysisError("INVALID_GIT_COMMIT") from None
    if (
        not oid_valid(tree, reader.repository.object_format)
        or sum(line.startswith(b"tree ") for line in lines) != 1
        or sum(line.startswith(b"author ") for line in lines) != 1
        or sum(line.startswith(b"committer ") for line in lines) != 1
    ):
        raise GitAnalysisError("INVALID_GIT_COMMIT")
    return tree
