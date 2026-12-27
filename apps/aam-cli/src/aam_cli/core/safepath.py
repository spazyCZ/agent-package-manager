"""One portable relative-path policy, and confinement checks for paths under a root.

The policy is the same on every platform, because a project (or an archive)
may be moved between them: a relative path may not contain drive letters,
colons (NTFS streams), reserved device names, characters Windows forbids,
trailing dots or spaces, empty or ``.``/``..`` components, backslashes or
control characters. Confinement then refuses any symlink below the root.

Descriptor-relative operations (``openat`` with no-follow on every step) are
not used: the checks below run just before each use, which closes the
scenarios of a pre-existing link but not a link swapped in during the call.
"""

import os
import re
from pathlib import Path

################################################################################
#                                                                              #
# ERRORS                                                                       #
#                                                                              #
################################################################################


class UnsafePathError(ValueError):
    """A path or section id would leave the root, breaks the portable policy, or follows a symlink."""


################################################################################
#                                                                              #
# POLICY                                                                       #
#                                                                              #
################################################################################

_KIND_RE = re.compile(r"^[a-z]{1,16}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9@][A-Za-z0-9._@+-]*(/[A-Za-z0-9][A-Za-z0-9._+-]*)?$")
_MAX_NAME = 128
_FORBIDDEN_CHARS = set('<>:"|?*\\')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def validate_component(part: str, shown: str) -> None:
    """Check one path component against the portable policy."""
    if part in ("", ".", ".."):
        raise UnsafePathError(f"Unsafe path: {shown!r}")
    if any(c in _FORBIDDEN_CHARS or ord(c) < 0x20 for c in part):
        raise UnsafePathError(f"Unsafe path: {shown!r}")
    if part.endswith((".", " ")):
        raise UnsafePathError(f"Unsafe path: {shown!r}")
    if part.split(".", 1)[0].upper() in _RESERVED:
        raise UnsafePathError(f"Unsafe path: {shown!r}")


def validate_relative_path(path: str) -> None:
    """Reject anything but a relative, forward-slash path of safe components."""
    if not path or path.startswith("/"):
        raise UnsafePathError(f"Unsafe path: {path!r}")
    for part in path.split("/"):
        validate_component(part, path)


def validate_section(section: str) -> None:
    """Check a section id ``kind:name``; names are artifact names, never paths."""
    kind, sep, name = section.partition(":")
    if not sep or not _KIND_RE.match(kind) or not name or len(name) > _MAX_NAME:
        raise UnsafePathError(f"Unsafe section id: {section!r}")
    if not _NAME_RE.match(name) or ".." in name.split("/"):
        raise UnsafePathError(f"Unsafe section id: {section!r}")


def validate_key(key: str) -> None:
    """Reject a record key that is not a safe relative path (plus an optional ``#kind:name`` section)."""
    path, hashed, section = key.partition("#")
    validate_relative_path(path)
    if hashed:
        validate_section(section)


################################################################################
#                                                                              #
# CONFINEMENT                                                                  #
#                                                                              #
################################################################################


def ensure_inside(root: Path, rel: str) -> Path:
    """Return ``root / rel`` after checking policy, ancestry and symlinks.

    Raises:
        UnsafePathError: *rel* breaks the policy, would resolve outside *root*,
            or any existing component (including the last one) is a symlink.
    """
    validate_key(rel)
    base = root.resolve()
    current = base
    for part in rel.partition("#")[0].split("/"):
        current = current / part
        if current.is_symlink():
            raise UnsafePathError(_link_message(base, current))
    target = base / rel.partition("#")[0]
    if not target.resolve().is_relative_to(base):
        raise UnsafePathError(f"Path leaves the project: {rel}")
    return base / rel


def _link_message(base: Path, link: Path) -> str:
    """Say exactly which path is a link, where it points, why it is refused, and what is planned."""
    try:
        shown = link.relative_to(base).as_posix()
    except ValueError:
        shown = str(link)
    target = os.readlink(link)
    return (
        f"{shown} is a symlink to {target}. AAM does not write through symlinks inside a project, "
        "because that could change files outside it. Nothing was changed. "
        "An explicit opt-in for linked folders (for example a dotfiles-managed .claude) is planned; "
        "until then, replace the link with a real folder."
    )


WORKSPACE_PATHS = (".aam", ".aam/packages", ".aam/backups", ".aam/aam-lock.yaml")


def check_workspace(project_dir: Path) -> None:
    """Refuse a project whose workspace, cache, backup or lock path is a symlink."""
    for rel in WORKSPACE_PATHS:
        ensure_inside(project_dir, rel)


def check_ancestors_below(trusted_root: Path, path: Path) -> None:
    """No component of *path* below *trusted_root* may be a symlink (the root itself may be)."""
    trusted = Path(os.path.abspath(trusted_root))
    absolute = Path(os.path.abspath(path))
    try:
        relative = absolute.relative_to(trusted)
    except ValueError:
        raise UnsafePathError(f"Path is outside {trusted_root}: {path}") from None
    current = trusted
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise UnsafePathError(_link_message(trusted, current))


def check_package_paths(project_dir: Path, fs_name: str, version: str | None = None) -> None:
    """Check the download, staging and package-swap paths of one package before any write.

    Covers the downloads directory and the partial and final download files, the staging
    subtree (with the folder that holds the previous package during a swap) and the package
    directory itself. A symlink anywhere on these paths refuses the operation.
    """
    packages = ".aam/packages"
    rels = [
        f"{packages}/.downloads",
        f"{packages}/.staging",
        f"{packages}/.staging/{fs_name}",
        f"{packages}/.staging/{fs_name}.old",
        f"{packages}/{fs_name}",
    ]
    if version is not None:
        rels += [
            f"{packages}/.downloads/{fs_name}-{version}.aam",
            f"{packages}/.downloads/.{fs_name}-{version}.aam.part",
        ]
    for rel in rels:
        ensure_inside(project_dir, rel)
