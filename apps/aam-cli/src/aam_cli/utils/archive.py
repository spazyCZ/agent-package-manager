"""Archive creation and extraction for ``.aam`` packages.

Uses Python's built-in ``tarfile`` module with gzip compression.
Security checks enforce:
  - No symlinks pointing outside the package directory
  - No absolute paths in the archive
  - Total archive size must not exceed 50 MB (FR-012)

Decision reference: R-002 in research.md.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import gzip
import logging
import os
import shutil
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from aam_cli.core.safepath import UnsafePathError, check_ancestors_below, validate_relative_path

################################################################################
#                                                                              #
# LOGGING                                                                      #
#                                                                              #
################################################################################

# Initialize logger for this module
logger = logging.getLogger(__name__)

################################################################################
#                                                                              #
# CONSTANTS                                                                    #
#                                                                              #
################################################################################

# Maximum archive size in bytes (50 MB per FR-012)
MAX_ARCHIVE_SIZE_BYTES: int = 50 * 1024 * 1024

# Archive file extension
ARCHIVE_EXTENSION: str = ".aam"

################################################################################
#                                                                              #
# FUNCTIONS                                                                    #
#                                                                              #
################################################################################


def create_archive(source_dir: Path, output_path: Path) -> Path:
    """Create a gzipped tar archive from a package directory.

    The archive includes all files under *source_dir* relative to
    *source_dir* itself (so ``aam.yaml`` appears at the archive root).

    Args:
        source_dir: Directory containing the package (must contain ``aam.yaml``).
        output_path: Target path for the ``.aam`` file.

    Returns:
        The path to the created archive.

    Raises:
        FileNotFoundError: If *source_dir* does not exist or has no ``aam.yaml``.
        ValueError: If the archive exceeds the 50 MB limit or contains
            unsafe entries (symlinks outside package, absolute paths).
    """
    logger.info(f"Creating archive: source='{source_dir}', output='{output_path}'")

    # -----
    # Step 1: Validate source directory
    # -----
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Source directory not found: {source_dir}")

    manifest_path = source_dir / "aam.yaml"
    if not manifest_path.is_file():
        raise FileNotFoundError(
            f"No aam.yaml found in {source_dir}. Run 'aam create-package' or 'aam init' first."
        )

    # -----
    # Step 2: Collect files and validate safety
    # -----
    resolved_source = source_dir.resolve()
    files_to_add: list[tuple[Path, str]] = []

    for root, dirs, filenames in os.walk(source_dir):
        root_path = Path(root)

        # -----
        # Skip excluded directories
        # -----
        dirs[:] = [
            d
            for d in dirs
            if d
            not in {
                ".git",
                "node_modules",
                ".venv",
                "venv",
                "__pycache__",
                ".mypy_cache",
                ".ruff_cache",
                ".pytest_cache",
                "dist",
                "build",
            }
        ]

        for filename in filenames:
            full_path = root_path / filename
            rel_path = full_path.relative_to(source_dir)
            arcname = str(rel_path)

            # -----
            # Security: reject absolute paths in the archive
            # -----
            if rel_path.is_absolute():
                raise ValueError(f"Absolute path detected in archive: {rel_path}")

            # -----
            # Security: reject symlinks pointing outside package dir
            # -----
            if full_path.is_symlink():
                link_target = full_path.resolve()
                if not str(link_target).startswith(str(resolved_source)):
                    raise ValueError(
                        f"Symlink points outside package directory: {rel_path} -> {link_target}"
                    )

            files_to_add.append((full_path, arcname))

    logger.debug(f"Collected {len(files_to_add)} files for archive")

    # -----
    # Step 3: Create the gzipped tar archive
    # -----
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with tarfile.open(output_path, "w:gz") as tar:
        for full_path, arcname in files_to_add:
            tar.add(full_path, arcname=arcname)

    # -----
    # Step 4: Enforce 50 MB size limit (FR-012)
    # -----
    archive_size = output_path.stat().st_size
    if archive_size > MAX_ARCHIVE_SIZE_BYTES:
        # Remove the oversized archive
        output_path.unlink(missing_ok=True)
        size_mb = archive_size / (1024 * 1024)
        raise ValueError(
            f"Archive size ({size_mb:.1f} MB) exceeds maximum of 50 MB. "
            "Reduce the number of files or exclude large assets."
        )

    size_kb = archive_size / 1024
    logger.info(
        f"Archive created successfully: path='{output_path}', "
        f"size={size_kb:.1f} KB, files={len(files_to_add)}"
    )

    return output_path


@dataclass(frozen=True)
class ExtractLimits:
    """Budgets enforced while an archive is extracted.

    Defaults (see :data:`DEFAULT_LIMITS`): 10,000 entries, 200 MB expanded in
    total, 50 MB per file, 32 path components. Only regular files and
    directories are accepted; links and devices are refused.
    """

    max_entries: int = 10_000
    max_total_bytes: int = 200_000_000
    max_file_bytes: int = 50_000_000
    max_depth: int = 32


DEFAULT_LIMITS = ExtractLimits()
_CHUNK = 64 * 1024
_HEADER_ALLOWANCE = 4096  # per entry: 512-byte header, padding, a long-name or pax record


class _Readable(Protocol):
    def read(self, size: int = -1, /) -> bytes: ...


class _BudgetedReader:
    """Counts the decompressed tar bytes, metadata included, and stops past a budget.

    ``tarfile`` reads pax and GNU long-name records itself before it yields a
    member, so the member-level counters never see them; this wrapper does.
    """

    def __init__(self, source: _Readable, budget: int) -> None:
        self._source = source
        self._budget = budget
        self._seen = 0

    def read(self, size: int = -1) -> bytes:
        data = self._source.read(size)
        self._seen += len(data)
        if self._seen > self._budget:
            raise ValueError(
                f"Archive expands beyond the total limit (too large: more than {self._budget} bytes of tar data)"
            )
        return data


def _safe_name(raw: str) -> str:
    """Normalize a member name and apply the portable path policy (drives, streams, reserved names)."""
    if raw.startswith("/"):
        raise ValueError(f"Absolute path in archive: {raw}")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise ValueError(f"Path traversal detected in archive: {raw}")
    if not parts or "\x00" in raw:
        raise ValueError(f"Unsafe entry name in archive: {raw!r}")
    name = "/".join(parts)
    try:
        validate_relative_path(name)
    except UnsafePathError:
        raise ValueError(f"Unsafe entry name in archive: {raw!r}") from None
    return name


def extract_archive(
    archive_path: Path,
    dest_dir: Path,
    limits: ExtractLimits = DEFAULT_LIMITS,
    trusted_root: Path | None = None,
) -> Path:
    """Extract a ``.aam`` archive to a destination directory.

    Every member is checked and written one at a time, and the budgets in
    *limits* are enforced against the bytes actually written. On any failure
    everything this call created is removed again.

    Args:
        archive_path: Path to the ``.aam`` archive file.
        dest_dir: Directory to extract into (created if missing).
        limits: Entry, size and depth budgets.
        trusted_root: If given, *dest_dir* must lie below it with no symlink on
            the way (the root itself may be one).

    Returns:
        Path to the extraction directory.

    Raises:
        FileNotFoundError: If the archive does not exist.
        ValueError: If the archive has unsafe entries or exceeds a budget.
        tarfile.TarError: If the archive is corrupted or not a valid tar.gz.
    """
    logger.info(f"Extracting archive: archive='{archive_path}', dest='{dest_dir}'")

    if not archive_path.is_file():
        raise FileNotFoundError(f"Archive not found: {archive_path}")

    try:
        if trusted_root is not None:
            check_ancestors_below(trusted_root, dest_dir)
        if dest_dir.is_symlink():
            raise UnsafePathError(f"Refusing to extract into a symlink: {dest_dir}")
    except UnsafePathError as exc:
        raise ValueError(str(exc)) from None

    existed = dest_dir.exists()
    dest_dir.mkdir(parents=True, exist_ok=True)
    root = dest_dir.resolve()
    created: list[Path] = []
    seen: set[str] = set()
    entries = 0
    total = 0

    try:
        budget = limits.max_total_bytes + limits.max_entries * _HEADER_ALLOWANCE
        with (
            archive_path.open("rb") as raw,
            gzip.GzipFile(fileobj=raw) as unzipped,
            tarfile.open(fileobj=_BudgetedReader(unzipped, budget), mode="r|") as tar,  # type: ignore[call-overload]
        ):
            for member in tar:
                entries += 1
                if entries > limits.max_entries:
                    raise ValueError(f"Archive has too many entries (limit {limits.max_entries})")
                if member.isdir() and all(p in ("", ".") for p in member.name.split("/")):
                    continue  # the root entry of `tar -c .`
                name = _safe_name(member.name)
                if len(name.split("/")) > limits.max_depth:
                    raise ValueError(f"Archive path is too deep (limit {limits.max_depth}): {name}")
                if not (member.isfile() or member.isdir()):
                    raise ValueError(f"Unsupported entry type in archive: {name}")
                if name in seen:
                    raise ValueError(f"Duplicate entry in archive: {name}")
                seen.add(name)

                target = root / name
                parts = name.split("/")
                for i in range(1, len(parts)):
                    if (root / "/".join(parts[:i])).is_symlink():
                        raise ValueError(f"Refusing to extract through a symlink: {name}")
                if target.is_symlink() or not target.resolve().is_relative_to(root):
                    raise ValueError(f"Archive entry escapes the destination: {name}")
                if member.isdir():
                    if not target.exists():
                        target.mkdir(parents=True)
                        created.append(target)
                    continue

                if member.size > limits.max_file_bytes:
                    raise ValueError(f"File too large in archive (limit {limits.max_file_bytes}): {name}")
                missing = [p for p in reversed(target.parents) if not p.exists() and p != root]
                target.parent.mkdir(parents=True, exist_ok=True)
                created.extend(missing)
                src = tar.extractfile(member)
                if src is None:
                    raise ValueError(f"Unreadable entry in archive: {name}")
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                mode = 0o755 if member.mode & 0o111 else 0o644
                fd = os.open(target, flags, mode)
                created.append(target)
                written = 0
                with os.fdopen(fd, "wb") as out:
                    while chunk := src.read(_CHUNK):
                        written += len(chunk)
                        total += len(chunk)
                        if written > limits.max_file_bytes:
                            raise ValueError(f"File too large in archive (limit {limits.max_file_bytes}): {name}")
                        if total > limits.max_total_bytes:
                            raise ValueError(
                                f"Archive expands beyond the total limit of {limits.max_total_bytes} bytes"
                            )
                        out.write(chunk)
    except BaseException:
        for path in reversed(created):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        if not existed:
            shutil.rmtree(dest_dir, ignore_errors=True)
        raise

    logger.info(f"Archive extracted successfully: dest='{dest_dir}'")
    return dest_dir


def extract_archive_checked(
    archive_path: Path,
    dest_dir: Path,
    limits: ExtractLimits = DEFAULT_LIMITS,
    trusted_root: Path | None = None,
) -> Path:
    """:func:`extract_archive` for downloaded archives: problems become ``AAM_ARCHIVE_INVALID``."""
    from aam_cli.registry.errors import RegistryError

    try:
        return extract_archive(archive_path, dest_dir, limits, trusted_root)
    except (ValueError, tarfile.TarError, EOFError) as exc:
        raise RegistryError("AAM_ARCHIVE_INVALID", f"The downloaded archive is not acceptable: {exc}") from None
