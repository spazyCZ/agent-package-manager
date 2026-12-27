"""Compare, plan and apply one package/harness pair against the user's files.

The install record of a pair maps every file (or shared-file section) the
package wrote to its SHA-256. :func:`classify` compares that baseline, the
files on disk now and the files a new version would write. :func:`apply_pair`
writes the result, honouring one of three modes for files the user changed:

* ``refuse``: nothing is written; :class:`LocalChangesError` lists the files;
* ``skip``: only clean files are written, the user's files stay as they are;
* ``force``: the user's files are first copied to ``.aam/backups/``, then
  overwritten.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import difflib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from packaging.version import InvalidVersion, Version

from aam_cli.core.deploy import (
    StagedEntry,
    apply_entries,
    current_sha256,
    split_key,
)
from aam_cli.core.safepath import UnsafePathError, ensure_inside
from aam_cli.core.workspace import HarnessRecord, LockedPackage

################################################################################
#                                                                              #
# LOGGING                                                                      #
#                                                                              #
################################################################################

logger = logging.getLogger(__name__)

################################################################################
#                                                                              #
# MODELS                                                                       #
#                                                                              #
################################################################################

Action = Literal["add", "change", "remove", "unchanged"]
State = Literal["clean", "modified", "missing", "untracked"]
Mode = Literal["refuse", "skip", "force"]


@dataclass
class FileChange:
    """What an update would do with one file or section, and what is in the way."""

    key: str
    action: Action
    state: State
    recorded: str | None = None  # baseline SHA-256 (None: not in the record)
    current: str | None = None  # SHA-256 on disk now (None: absent)
    new: str | None = None  # SHA-256 the new version writes (None: removed)

    @property
    def blocking(self) -> bool:
        """True when applying this change would overwrite or delete the user's work."""
        if self.action == "remove" and self.state == "missing":
            return False  # nothing is left to overwrite or delete
        return self.state != "clean" and self.action in ("change", "remove")

    @property
    def unresolved(self) -> bool:
        """True when the file on disk is not what the new version has and is not a clean removal.

        An edited, deleted or foreign file stays unresolved even when the new
        version would not change it: the pair is not at the new version.
        """
        if self.action == "remove" and self.state == "missing":
            return False
        return self.state != "clean" and self.current != self.new

    def as_dict(self) -> dict[str, str | bool | None]:
        return {
            "file": self.key,
            "action": self.action,
            "state": self.state,
            "blocking": self.blocking,
        }


def refusing_changes(changes: list[FileChange]) -> list[FileChange]:
    """Files that make the default mode refuse the whole package/harness pair.

    Any recorded file that was edited or deleted counts, even when the new
    version would not change it; so does a foreign file in the way.
    """
    return [
        c for c in changes
        if c.blocking or c.state in ("modified", "missing")
    ]


class LocalChangesError(Exception):
    """Files the user changed (or that are not ours) are in the way."""

    def __init__(self, changes: list[FileChange]) -> None:
        self.changes = changes
        super().__init__(
            "Local changes in the way: " + ", ".join(c.key for c in changes)
        )


class ForeignFilesError(LocalChangesError):
    """A first install would have to skip files that already exist and are not from AAM."""


@dataclass
class PairResult:
    """Outcome of :func:`apply_pair`."""

    files: dict[str, str]  # the new record: key -> sha256
    applied: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    backup_dir: Path | None = None
    undo: Callable[[], None] = lambda: None


################################################################################
#                                                                              #
# CLASSIFY                                                                     #
#                                                                              #
################################################################################


def classify(
    project_dir: Path,
    recorded: dict[str, str] | None,
    staged: dict[str, StagedEntry],
    restore: bool = False,
) -> list[FileChange]:
    """Compare baseline, disk and the new file set.

    Args:
        project_dir: Project root.
        recorded: The pair's baseline, or ``None`` when it is unknown.
        staged: What the new version would write.
        restore: A forced reinstall: files that differ from the version about to
            be written count as changes even if the version is the same one.

    Returns:
        One :class:`FileChange` per key in either set, sorted by key.
    """
    base = recorded or {}
    changes: list[FileChange] = []

    for key, entry in staged.items():
        cur = current_sha256(project_dir, key)
        rec = base.get(key)
        if rec is None:
            if cur is None:
                changes.append(FileChange(key, "add", "clean", None, None, entry.sha256))
            elif cur == entry.sha256:
                changes.append(FileChange(key, "unchanged", "clean", None, cur, entry.sha256))
            else:
                changes.append(FileChange(key, "change", "untracked", None, cur, entry.sha256))
        elif cur is None:
            action: Action = "change" if (entry.sha256 != rec or restore) else "unchanged"
            changes.append(FileChange(key, action, "missing", rec, None, entry.sha256))
        elif cur != rec:
            same = entry.sha256 == cur or (entry.sha256 == rec and not restore)
            action = "unchanged" if same else "change"
            changes.append(FileChange(key, action, "modified", rec, cur, entry.sha256))
        else:
            action = "unchanged" if entry.sha256 == rec else "change"
            changes.append(FileChange(key, action, "clean", rec, cur, entry.sha256))

    for key, rec in base.items():
        if key in staged:
            continue
        cur = current_sha256(project_dir, key)
        if cur is None:
            changes.append(FileChange(key, "remove", "missing", rec, None, None))
        elif cur == rec:
            changes.append(FileChange(key, "remove", "clean", rec, cur, None))
        else:
            changes.append(FileChange(key, "remove", "modified", rec, cur, None))

    return sorted(changes, key=lambda c: c.key)


def local_changes(project_dir: Path, recorded: dict[str, str]) -> list[str]:
    """Keys of recorded files that were edited or deleted since the install."""
    return sorted(k for k, sha in recorded.items() if current_sha256(project_dir, k) != sha)


def short_diff(project_dir: Path, change: FileChange, staged: dict[str, StagedEntry]) -> str:
    """A short unified diff of the user's file against the new version."""
    path, section = split_key(change.key)
    target = project_dir / path
    if section is not None or not target.is_file() or change.key not in staged:
        return ""
    try:
        old = target.read_text(encoding="utf-8").splitlines()
        new = staged[change.key].content.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return "(binary file)"
    lines = list(
        difflib.unified_diff(old, new, "your file", "new version", lineterm="", n=1)
    )
    if len(lines) > 24:
        lines = [*lines[:24], f"... ({len(lines) - 24} more lines)"]
    return "\n".join(lines)


################################################################################
#                                                                              #
# APPLY                                                                        #
#                                                                              #
################################################################################


def _backup(project_dir: Path, keys: list[str], backup_dir: Path) -> None:
    """Copy the user's current version of each key under *backup_dir*.

    A plain file keeps its relative path; a section of a shared file becomes one
    percent-encoded filename component. Every destination is checked to lie under
    the project without symlink ancestors before it is written.
    """
    try:
        rel_backup = backup_dir.relative_to(project_dir).as_posix()
    except ValueError:
        raise UnsafePathError(f"Backup directory is outside the project: {backup_dir}") from None
    for key in keys:
        path, section = split_key(key)
        src = ensure_inside(project_dir, path)
        if not src.is_file():
            continue
        name = path if section is None else f"{quote(path, safe='')}%23{quote(section, safe='')}"
        dest = ensure_inside(project_dir, f"{rel_backup}/{name}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(src.read_bytes())


def backup_path(project_dir: Path, fs_name: str) -> Path:
    """A fresh ``.aam/backups/<package>/<timestamp>/`` path (not yet created)."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    return project_dir / ".aam" / "backups" / fs_name / stamp


def apply_pair(
    project_dir: Path,
    recorded: dict[str, str] | None,
    staged: dict[str, StagedEntry],
    changes: list[FileChange],
    mode: Mode,
    backup_dir: Path | None = None,
) -> PairResult:
    """Apply *changes* in the given *mode* and return the new record.

    Raises:
        LocalChangesError: In ``refuse`` mode when any change is blocking.
    """
    blocking = [c for c in changes if c.blocking]
    if mode == "refuse" and refusing_changes(changes):
        raise LocalChangesError(refusing_changes(changes))

    result = PairResult(files=dict(recorded or {}))
    put: list[StagedEntry] = []
    remove: list[str] = []

    restored: list[FileChange] = []
    for c in changes:
        if c.action == "unchanged":
            if not c.unresolved:
                if c.new is not None and c.state != "missing":
                    result.files[c.key] = c.new
                continue
            if mode == "skip":
                result.skipped.append(c.key)  # the user's file stays; the pair is not complete
                continue
            if mode == "force" and c.new is not None:
                restored.append(c)
                put.append(staged[c.key])  # --force brings the file to the new version too
            continue
        if c.blocking and mode == "skip":
            result.skipped.append(c.key)
            continue
        if c.action == "remove":
            remove.append(c.key)
        else:
            put.append(staged[c.key])

    if mode == "force":
        clobbered = [c.key for c in [*blocking, *restored] if c.current is not None]
        if clobbered and backup_dir is not None:
            _backup(project_dir, clobbered, backup_dir)
            result.backup_dir = backup_dir

    result.undo = apply_entries(project_dir, put, remove)
    for entry in put:
        result.files[entry.key] = entry.sha256
        result.applied.append(entry.key)
    for key in remove:
        result.files.pop(key, None)
        result.applied.append(key)
    return result


def finalize_harness_record(
    rec: LockedPackage,
    harness: str,
    target_version: str,
    registry: str | None,
    result: PairResult,
    previous_version: str | None = None,
) -> None:
    """Record one applied pair on *rec* (a candidate copy, never the live record).

    A pair that left edited files out keeps its old version, so a later update
    still sees what is missing. The package version is the lowest harness version.
    """
    old = rec.harnesses.get(harness)
    if result.skipped:
        version = old.version if old is not None else (previous_version or target_version)
    else:
        version = target_version
    rec.harnesses[harness] = HarnessRecord(version=version, registry=registry, files=result.files)
    rec.version = min(
        (h.version for h in rec.harnesses.values()),
        key=lambda v: _version_key(v),
    )


def _version_key(v: str) -> Version:
    try:
        return Version(v)
    except InvalidVersion:
        return Version("0")
