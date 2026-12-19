"""Read-only descriptor view of ordinary local repositories; no original config parsing."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from helm_valuetrace.snapshot_analysis import AnalysisOutcome
from helm_valuetrace.snapshot_analysis.filesystem import signature

from .models import GitAnalysisError, limit, oid_valid


class LocalRepository:
    def __init__(self, root, private, budget, object_format):
        self.root = root
        self.budget = budget
        self.object_format = object_format
        self.descriptors = []
        self.manifest = {}
        self.reader = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.descriptors.append(self.reader)
        self.root_signature = signature(os.fstat(self.reader))
        try:
            metadata = os.stat(".git", dir_fd=self.reader, follow_symlinks=False)
        except FileNotFoundError:
            self.git_fd = os.dup(self.reader)  # Bare repository.
        else:
            if not stat.S_ISDIR(metadata.st_mode):
                raise GitAnalysisError("UNSUPPORTED_GIT_REPOSITORY")
            self.git_fd = os.open(
                ".git", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.reader
            )
        self.descriptors.append(self.git_fd)
        self.git_signature = signature(os.fstat(self.git_fd))
        for name in ("commondir", "gitdir", "shallow.lock"):
            try:
                os.stat(name, dir_fd=self.git_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise GitAnalysisError("UNSUPPORTED_GIT_REPOSITORY")
        self.objects_fd = os.open(
            "objects", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.git_fd
        )
        self.descriptors.append(self.objects_fd)
        self.objects_signature = signature(os.fstat(self.objects_fd))
        if not Path(f"/proc/self/fd/{self.objects_fd}").is_dir():
            raise GitAnalysisError(
                "GIT_DESCRIPTOR_VIEW_UNAVAILABLE", AnalysisOutcome.INTERNAL_ERROR
            )
        self.device = os.fstat(self.objects_fd).st_dev
        if (
            self.device != os.fstat(self.git_fd).st_dev
            or self.device != os.fstat(self.reader).st_dev
        ):
            raise GitAnalysisError("UNSAFE_GIT_STORAGE")
        self._regular(os.stat("HEAD", dir_fd=self.git_fd, follow_symlinks=False))
        self._inspect_store(self.objects_fd, ())
        self.private = private / "git-control"
        (self.private / "objects").mkdir(parents=True)
        (self.private / "refs").mkdir()
        (self.private / "empty").mkdir()
        (self.private / "home").mkdir()
        (self.private / "HEAD").write_text("ref: refs/heads/valuetrace-unused\n")
        version = 1 if object_format == "sha256" else 0
        config = f"[core]\nrepositoryformatversion = {version}\nbare = true\n"
        if object_format == "sha256":
            config += "[extensions]\nobjectFormat = sha256\n"
        (self.private / "config").write_text(config)

    def close(self):
        for descriptor in reversed(self.descriptors):
            os.close(descriptor)
        self.descriptors.clear()

    def _regular(self, info):
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_dev != self.device:
            raise GitAnalysisError("UNSAFE_GIT_STORAGE")

    def _inspect_store(self, descriptor, parts):
        self.budget.store_entry()
        names = []
        with os.scandir(descriptor) as entries:
            for entry in entries:
                self.budget.store_entry()
                names.append(entry.name)
        self.manifest[("directory", parts)] = signature(os.fstat(descriptor))
        for name in sorted(names):
            info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            path = (*parts, name)
            if stat.S_ISDIR(info.st_mode):
                if parts or not (name in ("info", "pack") or re.fullmatch(r"[0-9a-f]{2}", name)):
                    raise GitAnalysisError("UNSUPPORTED_GIT_STORAGE")
                child = os.open(
                    name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
                )
                try:
                    if os.fstat(child).st_dev != self.device:
                        raise GitAnalysisError("UNSAFE_GIT_STORAGE")
                    self._inspect_store(child, path)
                finally:
                    os.close(child)
                continue
            self._regular(info)
            if not parts:
                raise GitAnalysisError("UNSUPPORTED_GIT_STORAGE")
            if parts == ("info",):
                if name not in ("packs", "commit-graph"):
                    raise GitAnalysisError("UNSUPPORTED_GIT_STORAGE")
            elif parts == ("pack",):
                length = 40 if self.object_format == "sha1" else 64
                if not re.fullmatch(
                    r"pack-[0-9a-f]{" + str(length) + r"}\.(pack|idx|rev|bitmap|keep)", name
                ):
                    raise GitAnalysisError("UNSUPPORTED_GIT_STORAGE")
            elif not re.fullmatch(
                r"[0-9a-f]{38}" if self.object_format == "sha1" else r"[0-9a-f]{62}", name
            ):
                raise GitAnalysisError("UNSUPPORTED_GIT_STORAGE")
            self.budget.store_bytes += info.st_size
            if self.budget.store_bytes > self.budget.preparation.max_object_store_bytes:
                limit("GIT_OBJECT_STORE_BYTES_LIMIT")
            self.manifest[("file", path)] = signature(info)

    def _read_reference(self, parts):
        current = os.dup(self.git_fd)
        try:
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
                os.close(current)
                current = child
            before = os.stat(parts[-1], dir_fd=current, follow_symlinks=False)
            self._regular(before)
            if before.st_size > self.budget.preparation.max_reference_bytes:
                limit("GIT_REFERENCE_BYTES_LIMIT")
            descriptor = os.open(
                parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current
            )
            try:
                if signature(os.fstat(descriptor)) != signature(before):
                    raise GitAnalysisError("GIT_REPOSITORY_MUTATED")
                data = bytearray()
                while True:
                    self.budget.tick()
                    chunk = os.read(descriptor, min(65536, before.st_size + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > before.st_size:
                        raise GitAnalysisError("GIT_REPOSITORY_MUTATED")
                if len(data) != before.st_size or signature(os.fstat(descriptor)) != signature(
                    before
                ):
                    raise GitAnalysisError("GIT_REPOSITORY_MUTATED")
                if signature(
                    os.stat(parts[-1], dir_fd=current, follow_symlinks=False)
                ) != signature(before):
                    raise GitAnalysisError("GIT_REPOSITORY_MUTATED")
                return bytes(data)
            finally:
                os.close(descriptor)
        finally:
            os.close(current)

    def resolve(self, selector):
        if oid_valid(selector, self.object_format):
            return selector
        try:
            data = self._read_reference(tuple(selector.split("/")))
        except FileNotFoundError:
            data = None
        if data is not None:
            try:
                candidate = data.decode("ascii")
            except UnicodeError:
                raise GitAnalysisError("INVALID_GIT_REVISION") from None
            if candidate.endswith("\n"):
                candidate = candidate[:-1]
            if not oid_valid(candidate, self.object_format):
                # Symbolic branch chains are intentionally unsupported.
                raise GitAnalysisError("INVALID_GIT_REVISION")
            return candidate
        try:
            packed = self._read_reference(("packed-refs",))
        except FileNotFoundError:
            raise GitAnalysisError("MISSING_GIT_REVISION") from None
        candidate = None
        count = 0
        for line in packed.splitlines():
            if line.startswith((b"#", b"^")) or not line:
                continue
            count += 1
            if count > self.budget.preparation.max_tree_entries:
                limit("GIT_REFERENCE_ENTRIES_LIMIT")
            oid, separator, reference = line.partition(b" ")
            if not separator:
                raise GitAnalysisError("INVALID_GIT_REFERENCE_STORAGE")
            if reference == selector.encode("ascii"):
                try:
                    value = oid.decode("ascii")
                except UnicodeError:
                    raise GitAnalysisError("INVALID_GIT_REFERENCE_STORAGE") from None
                if candidate is not None or not oid_valid(value, self.object_format):
                    raise GitAnalysisError("INVALID_GIT_REFERENCE_STORAGE")
                candidate = value
        if candidate is None:
            raise GitAnalysisError("MISSING_GIT_REVISION")
        return candidate

    def verify(self):
        if signature(Path(self.root).stat(follow_symlinks=False)) != self.root_signature:
            raise GitAnalysisError("GIT_REPOSITORY_MUTATED")
        if signature(os.fstat(self.git_fd)) != self.git_signature:
            raise GitAnalysisError("GIT_REPOSITORY_MUTATED")
        for (kind, parts), expected in self.manifest.items():
            self.budget.tick()
            current = os.dup(self.objects_fd)
            try:
                for part in parts[:-1] if kind == "file" else parts:
                    child = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current
                    )
                    os.close(current)
                    current = child
                info = (
                    os.stat(parts[-1], dir_fd=current, follow_symlinks=False)
                    if kind == "file"
                    else os.fstat(current)
                )
                if signature(info) != expected:
                    raise GitAnalysisError("GIT_REPOSITORY_MUTATED")
            finally:
                os.close(current)

    def environment(self):
        empty = str(self.private / "empty")
        return {
            "PATH": os.defpath,
            "LANG": "C",
            "LC_ALL": "C",
            "HOME": str(self.private / "home"),
            "XDG_CONFIG_HOME": str(self.private / "home"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_COUNT": "0",
            "GIT_OBJECT_DIRECTORY": f"/proc/self/fd/{self.objects_fd}",
            "GIT_EXEC_PATH": empty,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_NO_LAZY_FETCH": "1",
        }

    def arguments(self, binary):
        return [
            binary,
            "--no-pager",
            "--no-replace-objects",
            "--git-dir=" + str(self.private),
            "-c",
            "protocol.allow=never",
            "-c",
            "core.hooksPath=" + str(self.private / "empty"),
            "-c",
            "core.commitGraph=false",
            "-c",
            "core.multiPackIndex=false",
        ]
