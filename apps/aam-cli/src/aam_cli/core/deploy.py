"""Staged deployment of a package into a project.

A package is first deployed by the platform adapter into an empty staging
tree. The result is a map ``key -> StagedEntry`` of everything the package
would write: whole files, and marker-delimited sections inside shared files
such as ``CLAUDE.md`` or ``AGENTS.md``. Only then is it applied to the real
project, file by file, with a snapshot so that any failure restores the
project exactly as it was.

Keys are project-relative paths (``.claude/skills/x/SKILL.md``) or, for a
section, ``<path>#<kind>:<name>`` (``CLAUDE.md#instruction:style``).
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import contextlib
import hashlib
import logging
import os
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from aam_cli.adapters.factory import create_adapter
from aam_cli.core.manifest import PackageManifest, load_manifest
from aam_cli.core.safepath import (  # noqa: F401  (re-exported)
    UnsafePathError,
    ensure_inside,
    validate_key,
    validate_section,
)
from aam_cli.registry.errors import RegistryError

################################################################################
#                                                                              #
# LOGGING                                                                      #
#                                                                              #
################################################################################

logger = logging.getLogger(__name__)

################################################################################
#                                                                              #
# MODELS & HELPERS                                                             #
#                                                                              #
################################################################################

_SECTION_RE = re.compile(
    r"<!-- BEGIN AAM: (?P<name>.+?) (?P<kind>[a-z]+) -->\n(?P<body>.*?)\n?<!-- END AAM: (?P=name) (?P=kind) -->\n?",
    re.DOTALL,
)


@dataclass
class StagedEntry:
    """One file or section a package wants to write."""

    key: str
    path: str  # project-relative file
    sha256: str
    content: bytes  # file bytes, or the section body


def split_key(key: str) -> tuple[str, str | None]:
    """Split a key into ``(path, "kind:name" | None)``."""
    path, _, section = key.partition("#")
    return path, (section or None)


def sha256_bytes(data: bytes) -> str:
    """Hex SHA-256 of *data*."""
    return hashlib.sha256(data).hexdigest()


def _section_body(text: str, section: str) -> str | None:
    kind, _, name = section.partition(":")
    for m in _SECTION_RE.finditer(text):
        if m.group("kind") == kind and m.group("name") == name:
            return m.group("body").strip()
    return None


def _splice_section(existing: str | None, section: str, body: str) -> str:
    """Insert or replace one section, keeping everything outside it."""
    kind, _, name = section.partition(":")
    block = f"<!-- BEGIN AAM: {name} {kind} -->\n{body.rstrip()}\n<!-- END AAM: {name} {kind} -->\n"
    if existing is None:
        return block
    for m in _SECTION_RE.finditer(existing):
        if m.group("kind") == kind and m.group("name") == name:
            before = existing[: m.start()].rstrip("\n")
            after = existing[m.end() :].lstrip("\n")
            out = (before + "\n\n" if before else "") + block
            return out + ("\n" + after if after.strip() else "")
    return existing.rstrip("\n") + "\n\n" + block if existing.strip() else block


def _drop_section(existing: str, section: str) -> str:
    kind, _, name = section.partition(":")
    for m in _SECTION_RE.finditer(existing):
        if m.group("kind") == kind and m.group("name") == name:
            out = (existing[: m.start()].rstrip("\n") + "\n" + existing[m.end() :].lstrip("\n")).strip()
            return out + "\n" if out else ""
    return existing


def current_sha256(project_dir: Path, key: str) -> str | None:
    """SHA-256 of what is on disk for *key* now, or ``None`` if absent."""
    path, section = split_key(key)
    target = ensure_inside(project_dir, path)
    if not target.is_file():
        return None
    if section is None:
        return sha256_bytes(target.read_bytes())
    body = _section_body(target.read_text(encoding="utf-8"), section)
    return None if body is None else sha256_bytes(body.encode())


################################################################################
#                                                                              #
# STAGING                                                                      #
#                                                                              #
################################################################################


class UnsupportedComponentError(RegistryError):
    """The package requires a component type that AAM cannot deploy."""


def check_components(manifest: PackageManifest) -> None:
    """Stop on a required component type that AAM cannot deploy; warn about optional ones."""
    label = f"{manifest.name}@{manifest.version}"
    required = [k for k, level in manifest.undeployed_components.items() if level == "required"]
    if required:
        raise UnsupportedComponentError(
            "AAM_CAPABILITY_REQUIRED",
            f"{label} requires {', '.join(required)}, which this version of AAM cannot deploy. "
            "Nothing was installed. Use --no-deploy to only download the package.",
        )
    for kind in manifest.undeployed_components:
        logger.warning(f"{label} contains {kind}, which AAM does not deploy; they are ignored")


def deploy_package_files(package_dir: Path, adapter: object) -> None:
    """Deploy every artifact of an extracted package through *adapter*."""
    manifest = load_manifest(package_dir)
    check_components(manifest)
    config_dict: dict[str, str] = {}
    for artifact_type, ref in manifest.all_artifacts:
        artifact_path = package_dir / ref.path
        method = getattr(adapter, f"deploy_{artifact_type}")
        method(artifact_path, ref, config_dict)
    logger.info(f"Deployed {manifest.artifact_count} artifacts from {manifest.name}@{manifest.version}")


def stage_package(package_dir: Path, adapter_name: str, stage_root: Path) -> dict[str, StagedEntry]:
    """Deploy a package into *stage_root* (must be empty) and list the result."""
    stage_root.mkdir(parents=True, exist_ok=True)
    adapter = create_adapter(adapter_name, stage_root)
    deploy_package_files(package_dir, adapter)

    entries: dict[str, StagedEntry] = {}
    for file in sorted(p for p in stage_root.rglob("*") if p.is_file()):
        rel = file.relative_to(stage_root).as_posix()
        data = file.read_bytes()
        sections = list(_SECTION_RE.finditer(data.decode("utf-8", errors="ignore")))
        if sections:
            for m in sections:
                validate_section(f"{m.group('kind')}:{m.group('name')}")
                key = f"{rel}#{m.group('kind')}:{m.group('name')}"
                body = m.group("body").strip().encode()
                entries[key] = StagedEntry(key, rel, sha256_bytes(body), body)
        else:
            entries[rel] = StagedEntry(rel, rel, sha256_bytes(data), data)
    return entries


################################################################################
#                                                                              #
# APPLY WITH ROLLBACK                                                          #
#                                                                              #
################################################################################


def apply_entries(
    project_dir: Path,
    put: list[StagedEntry],
    remove: list[str],
) -> Callable[[], None]:
    """Write *put* entries and delete *remove* keys.

    Everything is undone if a write fails. On success the returned function
    undoes the whole change (used when a later step of a larger operation fails).
    """
    # Containment is checked for every destination before the first change.
    touched = {split_key(e.key)[0] for e in put} | {split_key(k)[0] for k in remove}
    for e in put:
        validate_key(e.key)
    for k in remove:
        validate_key(k)
    paths = {rel: ensure_inside(project_dir, rel) for rel in touched}
    snapshot: dict[str, bytes | None] = {}
    for rel, f in paths.items():
        snapshot[rel] = f.read_bytes() if f.is_file() else None
    created_dirs: list[Path] = []

    def undo() -> None:
        for rel, data in snapshot.items():
            try:
                f = ensure_inside(project_dir, rel)
            except UnsafePathError:
                logger.error(f"Not restoring {rel}: the path became unsafe")
                continue
            if data is None:
                f.unlink(missing_ok=True)
            else:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(data)
        for d in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
            with contextlib.suppress(OSError):
                d.rmdir()

    def _mkdirs(parent: Path) -> None:
        missing = []
        p = parent
        while not p.exists():
            missing.append(p)
            p = p.parent
        parent.mkdir(parents=True, exist_ok=True)
        created_dirs.extend(missing)

    def _write(target: Path, data: bytes) -> None:
        _mkdirs(target.parent)
        tmp = target.with_name(f".{target.name}.{secrets.token_hex(8)}.aam-tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(tmp, flags, 0o666)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)

    try:
        for key in remove:
            rel, section = split_key(key)
            target = paths[rel]
            if not target.is_file():
                continue
            if section is None:
                target.unlink()
            else:
                text = _drop_section(target.read_text(encoding="utf-8"), section)
                if text:
                    _write(target, text.encode())
                else:
                    target.unlink()
        for entry in put:
            rel, section = split_key(entry.key)
            target = paths[rel]
            if section is None:
                _write(target, entry.content)
            else:
                existing = target.read_text(encoding="utf-8") if target.is_file() else None
                _write(target, _splice_section(existing, section, entry.content.decode()).encode())
    except BaseException:
        undo()
        raise
    _prune_empty_dirs(project_dir, [split_key(k)[0] for k in remove])
    return undo


def _prune_empty_dirs(project_dir: Path, rels: list[str]) -> list[Path]:
    """Remove directories left empty by deleted files, never the project root."""
    pruned: list[Path] = []
    for rel in rels:
        parent = (project_dir / rel).parent
        while parent != project_dir and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            pruned.append(parent)
            parent = parent.parent
    return pruned
