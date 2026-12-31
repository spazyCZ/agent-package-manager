"""Update and outdated checks for packages installed from a registry.

The plan for one package/harness pair is: ask the registry for the target
version, download and verify it, stage the files it would write, and compare
them with the install record and with the user's files (see
:mod:`aam_cli.core.update`). Nothing outside the record is touched, and the
lock file is written last.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version

from aam_cli.adapters.factory import create_adapter
from aam_cli.core.config import AamConfig, canonical_registry_url
from aam_cli.core.deploy import StagedEntry, current_sha256, stage_package
from aam_cli.core.installer import install_packages
from aam_cli.core.manifest import load_manifest
from aam_cli.core.platforms import normalize_platform
from aam_cli.core.resolver import DependencyConflictError, ResolvedPackage, resolve_dependencies
from aam_cli.core.safepath import check_package_paths, check_workspace
from aam_cli.core.transaction import RecoveryIncompleteError, Transaction, check_no_pending_recovery
from aam_cli.core.update import (
    FileChange,
    LocalChangesError,
    Mode,
    PairResult,
    apply_pair,
    backup_path,
    classify,
    finalize_harness_record,
    local_changes,
    refusing_changes,
    short_diff,
)
from aam_cli.core.workspace import (
    HarnessRecord,
    LockedPackage,
    ensure_workspace,
    get_packages_dir,
    read_lock_file,
    write_lock_file,
)
from aam_cli.registry.base import Registry
from aam_cli.registry.errors import RegistryError
from aam_cli.registry.factory import create_registry
from aam_cli.registry.routing import RegistryRouter
from aam_cli.utils.archive import extract_archive_checked as extract_archive
from aam_cli.utils.naming import parse_package_name, to_filesystem_name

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


@dataclass
class Target:
    """The version an update would move to, or why there is none."""

    version: str | None
    status: str  # update | up_to_date | major | unavailable | yanked
    reason: str = ""
    installed_yanked: bool = False


@dataclass
class PairReport:
    """Plan and outcome for one package/harness pair."""

    harness: str
    status: str = "planned"  # planned | updated | partial | refused | adopted | failed | up_to_date
    baseline_known: bool = True
    changes: list[FileChange] = field(default_factory=list)
    diffs: dict[str, str] = field(default_factory=dict)
    backup_dir: str | None = None
    message: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "harness": self.harness,
            "status": self.status,
            "baseline_known": self.baseline_known,
            "files": [c.as_dict() for c in self.changes],
            "backup": self.backup_dir,
            "message": self.message,
        }


@dataclass
class PackageReport:
    """Plan and outcome for one package."""

    name: str
    registry: str
    installed: str
    target: str | None = None
    status: str = "up_to_date"  # update | up_to_date | major | unavailable | yanked | held | failed
    reason: str = ""
    pairs: list[PairReport] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "registry": self.registry,
            "installed": self.installed,
            "target": self.target,
            "status": self.status,
            "reason": self.reason,
            "harnesses": [p.as_dict() for p in self.pairs],
        }

    @property
    def failed(self) -> bool:
        return self.status == "failed" or any(p.status in ("refused", "failed") for p in self.pairs)


@dataclass
class OutdatedRow:
    """One registry package in ``aam outdated``."""

    name: str
    registry: str
    installed: str
    latest: str | None
    outdated: bool
    local_changes: bool
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "registry": self.registry,
            "installed": self.installed,
            "latest": self.latest,
            "outdated": self.outdated,
            "has_local_modifications": self.local_changes,
            "note": self.note,
        }


################################################################################
#                                                                              #
# TARGET VERSION                                                               #
#                                                                              #
################################################################################


def _parse(v: str) -> Version | None:
    try:
        return Version(v)
    except InvalidVersion:
        return None


def resolve_target(
    registry: Registry,
    name: str,
    installed: str,
    to: str | None = None,
    allow_major: bool = False,
) -> Target:
    """Choose the version to move to.

    Default is the ``latest`` tag; ``to`` is exact. Yanked versions are never
    chosen. A different major version needs ``allow_major``.
    """
    meta = registry.get_metadata(name)
    yanked = {v.version for v in meta.versions if v.yanked}
    live = [v.version for v in meta.versions if not v.yanked]
    installed_yanked = installed in yanked

    if to:
        if to in yanked:
            return Target(None, "yanked", f"Version {to} was yanked and cannot be installed",
                          installed_yanked)
        if to not in live:
            return Target(None, "unavailable", f"Version {to} does not exist", installed_yanked)
        chosen = to
    else:
        tag = meta.dist_tags.get("latest")
        if tag and tag in live:
            chosen = tag
        else:
            stable = [v for v in live if (p := _parse(v)) is not None and not p.is_prerelease]
            pool = stable or [v for v in live if _parse(v) is not None]
            if not pool:
                return Target(None, "unavailable", "No installable version", installed_yanked)
            chosen = max(pool, key=lambda v: Version(v))

    new, old = _parse(chosen), _parse(installed)
    if new is not None and old is not None:
        if not to and new <= old:
            return Target(chosen, "up_to_date", "", installed_yanked)
        if new == old:
            return Target(chosen, "up_to_date", "", installed_yanked)
        if new.major != old.major and not allow_major:
            return Target(
                chosen, "major",
                f"{installed} -> {chosen} changes the major version; use --allow-major",
                installed_yanked,
            )
    return Target(chosen, "update", "", installed_yanked)


################################################################################
#                                                                              #
# HELPERS                                                                      #
#                                                                              #
################################################################################


def registry_packages(
    config: AamConfig, lock_packages: dict[str, LockedPackage], names: list[str] | None
) -> list[tuple[str, LockedPackage, Registry]]:
    """Locked packages that came from a configured registry (not a git source)."""
    out: list[tuple[str, LockedPackage, Registry]] = []
    for name, rec in lock_packages.items():
        if names and name not in names:
            continue
        if rec.source_name or rec.source_commit:
            continue
        source = config.get_locked_registry(rec.source, rec.registry_url)
        if source is None or source.type not in ("http", "local"):
            continue
        out.append((name, rec, create_registry(source)))
    return out


def unreachable_registry_packages(
    config: AamConfig, lock_packages: dict[str, LockedPackage], names: list[str] | None
) -> list[tuple[str, LockedPackage, str]]:
    """Packages whose recorded registry URL is not configured here, with the reason."""
    return [
        (
            name, rec,
            f"Installed from {rec.registry_url}, which is not configured. "
            "Add it with 'aam registry add'.",
        )
        for name, rec in lock_packages.items()
        if rec.registry_url
        and (not names or name in names)
        and config.get_locked_registry(rec.source, rec.registry_url) is None
    ]


def _harnesses(
    rec: LockedPackage, config: AamConfig, platform: str | None
) -> list[tuple[str, HarnessRecord | None]]:
    """Harnesses to handle: the recorded ones, or the default one for old records."""
    wanted = normalize_platform(platform, strict=False) if platform else None
    if rec.harnesses:
        items: list[tuple[str, HarnessRecord | None]] = [
            (h, r) for h, r in rec.harnesses.items() if wanted in (None, h)
        ]
        return items
    return [(wanted or normalize_platform(config.default_platform, strict=False), None)]


################################################################################
#                                                                              #
# OUTDATED                                                                     #
#                                                                              #
################################################################################


def check_registry_outdated(
    config: AamConfig, project_dir: Path, allow_major: bool = True
) -> list[OutdatedRow]:
    """Installed registry packages with the newest allowed version."""
    lock = read_lock_file(project_dir)
    rows: list[OutdatedRow] = []
    for name, rec, registry in registry_packages(config, lock.packages, None):
        installed = min(
            [r.version for r in rec.harnesses.values()] or [rec.version],
            key=lambda v: _parse(v) or Version("0"),
        )
        changed = any(local_changes(project_dir, r.files) for r in rec.harnesses.values())
        try:
            target = resolve_target(registry, name, installed, None, allow_major)
        except (RegistryError, KeyError) as exc:
            rows.append(OutdatedRow(name, rec.source, installed, None, False, changed, str(exc)))
            continue
        note = "installed version was yanked" if target.installed_yanked else ""
        rows.append(
            OutdatedRow(
                name, rec.source, installed, target.version,
                target.status in ("update", "major"), changed, note,
            )
        )
    for name, rec, reason in unreachable_registry_packages(config, lock.packages, None):
        changed = any(local_changes(project_dir, r.files) for r in rec.harnesses.values())
        rows.append(OutdatedRow(name, rec.source, rec.version, None, False, changed, reason))
    return rows


################################################################################
#                                                                              #
# UPDATE                                                                       #
#                                                                              #
################################################################################


def adopt_baseline(project_dir: Path, name: str, config: AamConfig, platform: str | None) -> list[PairReport]:
    """Record the files now on disk as the baseline of the installed version."""
    check_workspace(project_dir)
    lock = read_lock_file(project_dir)
    rec = lock.packages[name]
    scope, base = parse_package_name(name)
    package_dir = get_packages_dir(project_dir) / to_filesystem_name(scope, base)
    if not package_dir.is_dir():
        raise RegistryError("AAM_PACKAGE_NOT_INSTALLED", f"No installed files found for {name}")
    reports: list[PairReport] = []
    work = get_packages_dir(project_dir) / ".staging" / "adopt"
    try:
        for harness, _ in _harnesses(rec, config, platform):
            staged = stage_package(package_dir, harness, work / harness)
            files = {k: sha for k in staged if (sha := current_sha256(project_dir, k)) is not None}
            rec.harnesses[harness] = HarnessRecord(version=rec.version, registry=rec.source, files=files)
            reports.append(PairReport(harness, "adopted", True, message=f"{len(files)} files recorded"))
    finally:
        shutil.rmtree(get_packages_dir(project_dir) / ".staging", ignore_errors=True)
    write_lock_file(lock, project_dir)
    return reports


def run_update(
    project_dir: Path,
    config: AamConfig,
    names: list[str] | None = None,
    platform: str | None = None,
    to: str | None = None,
    allow_major: bool = False,
    dry_run: bool = False,
    mode: Mode = "refuse",
) -> list[PackageReport]:
    """Plan (and unless *dry_run* apply) updates of registry packages."""
    ensure_workspace(project_dir)
    packages_dir = get_packages_dir(project_dir)
    check_no_pending_recovery(packages_dir)
    lock = read_lock_file(project_dir)
    reports: list[PackageReport] = []

    todo = registry_packages(config, lock.packages, names)
    for index, (name, rec, registry) in enumerate(todo):
        rec = lock.packages.get(name, rec)  # an earlier update may have moved it as a dependency
        report = PackageReport(name=name, registry=rec.source, installed=rec.version)
        reports.append(report)
        keep_staging = False
        try:
            _update_one(project_dir, packages_dir, lock, name, rec, registry, config, report,
                        platform, to, allow_major, dry_run, mode)
        except DependencyConflictError as exc:
            report.status = "held"
            report.reason = str(exc)
        except RegistryError as exc:
            report.status = "failed"
            report.reason = str(exc)
            keep_staging = isinstance(exc, RecoveryIncompleteError)
        finally:
            if not keep_staging:
                shutil.rmtree(packages_dir / ".staging", ignore_errors=True)
            shutil.rmtree(packages_dir / ".downloads", ignore_errors=True)
        if keep_staging:
            # The shared staging folder holds this package's old tree: no other package may run.
            report.reason += " The update stopped here; the remaining packages were not processed."
            for later_name, later_rec, _ in todo[index + 1:]:
                reports.append(PackageReport(
                    name=later_name, registry=later_rec.source, installed=later_rec.version,
                    status="skipped", reason="not processed: an earlier package needs recovery",
                ))
            break
    for name, rec, reason in unreachable_registry_packages(config, lock.packages, names):
        reports.append(PackageReport(
            name=name, registry=rec.source, installed=rec.version,
            status="unavailable", reason=reason,
        ))
    return reports


def _update_one(
    project_dir: Path,
    packages_dir: Path,
    lock: Any,
    name: str,
    rec: LockedPackage,
    registry: Registry,
    config: AamConfig,
    report: PackageReport,
    platform: str | None,
    to: str | None,
    allow_major: bool,
    dry_run: bool,
    mode: Mode,
) -> None:
    pairs = _harnesses(rec, config, platform)
    if platform and rec.harnesses and not pairs:
        report.status = "failed"
        report.reason = f"{name} is not installed for {normalize_platform(platform, strict=False)}"
        return

    installed = min([r.version for _, r in pairs if r] or [rec.version],
                    key=lambda v: _parse(v) or Version("0"))
    report.installed = installed
    target = resolve_target(registry, name, installed, to, allow_major)
    report.target, report.status, report.reason = target.version, target.status, target.reason
    if target.installed_yanked:
        report.reason = (report.reason + " (installed version was yanked)").strip()
    if target.status != "update" or target.version is None:
        return

    # Raises when another installed package does not allow this version, or when
    # a dependency of the new version cannot be resolved.
    needed = [
        pkg
        for pkg in resolve_dependencies(
            [(name, f"=={target.version}")], RegistryRouter(config),
            installed=lock.packages, root_registry=registry.name,
        )
        if pkg.name != name and not pkg.keep
    ]
    if needed:
        names = ", ".join(f"{pkg.name}@{pkg.version}" for pkg in needed)
        report.reason = f"{report.reason} Dependencies to install: {names}".strip()

    scope, base = parse_package_name(name)
    fs_name = to_filesystem_name(scope, base)
    check_package_paths(project_dir, fs_name, target.version)
    staging = packages_dir / ".staging" / fs_name
    shutil.rmtree(staging, ignore_errors=True)
    archive = registry.download(name, target.version, packages_dir / ".downloads")
    new_dir = staging / "package"
    extract_archive(archive, new_dir, trusted_root=project_dir)

    staged_by_harness: dict[str, dict[str, StagedEntry]] = {}
    for harness, hrec in pairs:
        pair = PairReport(harness, baseline_known=hrec is not None)
        report.pairs.append(pair)
        staged = stage_package(new_dir, harness, staging / "tree" / harness)
        staged_by_harness[harness] = staged
        pair.changes = classify(project_dir, hrec.files if hrec else None, staged)
        for c in refusing_changes(pair.changes):
            pair.diffs[c.key] = short_diff(project_dir, c, staged)
        if hrec is None:
            pair.message = "no install record: the baseline is unknown (use --adopt, or --force)"

    if dry_run:
        for pair in report.pairs:
            pair.status = "planned"
        return

    # -----
    # Everything the commit phase needs from the registry is fetched first
    # -----
    checksum = _checksum(registry, name, target.version)
    dependencies = dict(load_manifest(new_dir).dependencies)
    will_apply = any(
        (pair.harness in rec.harnesses or mode == "force")
        and not (mode == "refuse" and refusing_changes(pair.changes))
        for pair in report.pairs
    )
    if needed and will_apply:
        _install_needed(needed, [p.harness for p in report.pairs], config, project_dir, mode)
        lock.packages = read_lock_file(project_dir).packages

    # -----
    # Commit phase: one transaction. The live lock is changed only after it is
    # published; a failure restores files and package directories.
    # -----
    tx = Transaction()
    candidate = rec.model_copy(deep=True)
    old_dir = packages_dir / fs_name
    try:
        applied: list[PairResult] = []
        for pair in report.pairs:
            hrec = rec.harnesses.get(pair.harness)
            if hrec is None and mode != "force":
                pair.status = "refused"
                continue
            try:
                res = apply_pair(
                    project_dir, hrec.files if hrec else None,
                    staged_by_harness[pair.harness], pair.changes, mode,
                    backup_path(project_dir, fs_name),
                )
            except LocalChangesError as exc:
                pair.status = "refused"
                pair.message = f"{len(exc.changes)} file(s) edited or deleted locally"
                continue
            tx.on_rollback(res.undo)
            applied.append(res)
            pair.status = "partial" if res.skipped else "updated"
            pair.backup_dir = str(res.backup_dir) if res.backup_dir else None
            finalize_harness_record(
                candidate, pair.harness, target.version, registry.name, res, rec.version
            )

        if applied:
            tx.swap_directory(new_dir, old_dir, packages_dir / ".staging" / f"{fs_name}.old")
            if not any(r.skipped for r in applied) and all(
                p.status in ("updated", "partial") for p in report.pairs
            ):
                candidate.checksum = checksum or candidate.checksum
                candidate.dependencies = dependencies
                source = config.get_registry_by_name(registry.name)
                if source is not None:
                    candidate.source = source.name
                    candidate.registry_url = canonical_registry_url(source.url)
            published = lock.model_copy(deep=True)
            published.packages[name] = candidate
            write_lock_file(published, project_dir)
            lock.packages[name] = candidate
        tx.commit()
    except BaseException as exc:
        failure = tx.fail_with(exc)
        for pair in report.pairs:
            if pair.status in ("updated", "partial"):
                pair.status = "failed"
        report.status = "failed"
        if failure is exc:
            raise
        raise failure from exc


def _install_needed(
    needed: list[ResolvedPackage],
    harnesses: list[str],
    config: AamConfig,
    project_dir: Path,
    mode: Mode,
) -> None:
    """Install dependencies of a new version before the version itself."""
    for harness in harnesses:
        try:
            install_packages(
                needed, create_adapter(harness, project_dir), config, project_dir,
                local_changes=mode, keep_staging=True,
            )
        except LocalChangesError as exc:
            raise RegistryError(
                "AAM_LOCAL_CHANGES", f"A dependency has files that were changed locally: {exc}"
            ) from exc


def _checksum(registry: Registry, name: str, version: str) -> str:
    getter = getattr(registry, "get_version_checksum", None)
    return str(getter(name, version)) if getter else ""
