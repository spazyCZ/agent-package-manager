"""Package installer — download, extract, verify, and deploy.

Orchestrates the full install flow:
  1. Download archives from registries
  2. Verify checksums
  3. Extract to ``.aam/packages/``
  4. Deploy via platform adapter
  5. Write lock file
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import logging
import shutil
from pathlib import Path

from aam_cli.adapters.base import PlatformAdapter
from aam_cli.core.config import AamConfig, canonical_registry_url
from aam_cli.core.deploy import (
    StagedEntry,
    deploy_package_files,
    stage_package,
)
from aam_cli.core.manifest import PackageManifest, find_manifest, load_manifest
from aam_cli.core.resolver import ResolvedPackage
from aam_cli.core.safepath import check_package_paths
from aam_cli.core.transaction import Transaction, check_no_pending_recovery
from aam_cli.core.update import (
    ForeignFilesError,
    Mode,
    PairResult,
    apply_pair,
    backup_path,
    classify,
    finalize_harness_record,
)
from aam_cli.core.workspace import (
    LockedPackage,
    LockFile,
    ensure_workspace,
    get_packages_dir,
    read_lock_file,
    write_lock_file,
)
from aam_cli.registry.base import Registry
from aam_cli.registry.errors import ChecksumMismatchError, RegistryError
from aam_cli.registry.factory import create_registry
from aam_cli.registry.routing import RegistryRouter
from aam_cli.utils.checksum import verify_sha256
from aam_cli.utils.naming import parse_package_name, to_filesystem_name

################################################################################
#                                                                              #
# LOGGING                                                                      #
#                                                                              #
################################################################################

# Initialize logger for this module
logger = logging.getLogger(__name__)

################################################################################
#                                                                              #
# INSTALLER                                                                    #
#                                                                              #
################################################################################


def install_packages(
    resolved_packages: list[ResolvedPackage],
    adapter: PlatformAdapter | None,
    config: AamConfig,
    project_dir: Path | None = None,
    no_deploy: bool = False,
    force: bool = False,
    local_changes: Mode = "refuse",
    keep_staging: bool = False,
) -> list[str]:
    """Install resolved packages: download, verify, extract, deploy.

    Args:
        resolved_packages: Packages to install (from the resolver).
        adapter: Platform adapter for deployment (None if --no-deploy).
        config: AAM configuration.
        project_dir: Project root directory.
        no_deploy: If True, skip platform deployment.
        force: If True, reinstall even if already installed.
        keep_staging: Leave the staging folder in place (the caller still uses it).
        local_changes: What to do with files the user changed (``refuse``,
            ``skip`` or ``force``; ``force`` saves them under ``.aam/backups/``).

    Returns:
        List of installed package names (including version).

    Raises:
        ChecksumMismatchError: If checksum verification fails.
        LocalChangesError: In ``refuse`` mode when user-changed files are in the way.
    """
    logger.info(
        f"Installing {len(resolved_packages)} packages: no_deploy={no_deploy}, force={force}"
    )

    ensure_workspace(project_dir)
    packages_dir = get_packages_dir(project_dir)
    check_no_pending_recovery(packages_dir)
    project_root = (project_dir or Path.cwd()).resolve()

    lock = read_lock_file(project_dir)
    candidate = lock.model_copy(deep=True)
    installed_names: list[str] = []
    tx = Transaction()

    try:
        _install_loop(
            resolved_packages, adapter, config, no_deploy, force,
            candidate, packages_dir, project_root, installed_names, local_changes, tx,
        )
        if installed_names:
            write_lock_file(candidate, project_dir)  # publication: the record comes last
        tx.commit()
    except BaseException as exc:
        failure = tx.fail_with(exc)
        if failure is exc:
            raise
        raise failure from exc
    finally:
        _cleanup(packages_dir, keep_staging=keep_staging or tx.incomplete)
    return installed_names


def _install_loop(
    resolved_packages: list[ResolvedPackage],
    adapter: PlatformAdapter | None,
    config: AamConfig,
    no_deploy: bool,
    force: bool,
    lock: LockFile,
    packages_dir: Path,
    project_root: Path,
    installed_names: list[str],
    local_changes: Mode,
    tx: Transaction,
) -> None:
    """Apply each package to *lock* (a candidate copy) and the project; see :func:`install_packages`."""
    router = RegistryRouter(config)
    sources: dict[str, str] = {}
    for name, rec in lock.packages.items():
        locked_source = router.locked_source(rec)
        sources[name] = locked_source.name if locked_source is not None else rec.source
    sources.update({pkg.name: pkg.source for pkg in resolved_packages})

    for pkg in resolved_packages:
        pkg_label = f"{pkg.name}@{pkg.version}"
        reinstall = force and not pkg.keep  # --force is about the requested package

        # -----
        # Check if already installed (skip unless --force)
        # -----
        if pkg.name in lock.packages and not reinstall:
            existing = lock.packages[pkg.name]
            deploys_new_harness = (
                adapter is not None
                and not no_deploy
                and bool(existing.harnesses)
                and adapter.name not in existing.harnesses
            )
            if existing.version == pkg.version and not deploys_new_harness:
                logger.info(f"Already installed: {pkg_label}, skipping")
                continue

        # -----
        # Step 1: Download the archive (verified inside the registry client)
        # -----
        logger.info(f"Downloading {pkg_label} from '{pkg.source}'")

        scope, base_name = parse_package_name(pkg.name)
        check_package_paths(project_root, to_filesystem_name(scope, base_name), pkg.version)
        registry = _get_registry(pkg.source, config)
        registry_url = _registry_url(pkg.source, config)
        archive_dest = packages_dir / ".downloads"
        archive_path = registry.download(pkg.name, pkg.version, archive_dest)

        # -----
        # Step 2: Verify checksum (fail closed: nothing has been touched yet)
        # -----
        if pkg.checksum and config.security.require_checksum:
            if not verify_sha256(archive_path, pkg.checksum):
                raise ChecksumMismatchError(
                    f"Checksum verification failed for {pkg_label}. The archive may be corrupted."
                )
            logger.info(f"Checksum verified: {pkg_label}")

        # -----
        # Step 3: Extract and stage the deployment away from the project
        # -----
        scope, base_name = parse_package_name(pkg.name)
        fs_name = to_filesystem_name(scope, base_name)
        extract_dir = packages_dir / fs_name
        staging_dir = packages_dir / ".staging" / fs_name

        from aam_cli.utils.archive import extract_archive_checked as extract_archive

        if staging_dir.exists():
            shutil.rmtree(staging_dir)
        extract_archive(archive_path, staging_dir / "package", trusted_root=project_root)
        staged_package = staging_dir / "package"

        entries: dict[str, StagedEntry] = {}
        if not no_deploy and adapter is not None:
            entries = stage_package(staged_package, adapter.name, staging_dir / "tree")

        # -----
        # Step 4: Read what the record needs before anything is changed
        # -----
        deps: dict[str, str] = {}
        if find_manifest(staged_package) is not None:
            manifest = load_manifest(staged_package)
            deps = dict(manifest.dependencies)
            _check_dependency_sources(manifest, router, sources)

        # -----
        # Step 5: Apply. Every step registers its undo; nothing is discarded
        # before the record is published.
        # -----
        harness = adapter.name if (adapter is not None and not no_deploy) else None
        previous = lock.packages.get(pkg.name)
        recorded = (
            previous.harnesses[harness].files
            if previous is not None and harness is not None and harness in previous.harnesses
            else None
        )
        changes = classify(project_root, recorded, entries, restore=reinstall) if harness is not None else []
        foreign = [c for c in changes if c.state == "untracked" and c.action == "change"]
        if previous is None and local_changes == "skip" and foreign:
            # A first install cannot be recorded as complete while skipping files: stop before any change.
            raise ForeignFilesError(foreign)
        tx.swap_directory(staged_package, extract_dir, packages_dir / ".staging" / f"{fs_name}.old")
        pair: PairResult | None = None
        if harness is not None:
            pair = apply_pair(
                project_root, recorded, entries, changes, local_changes,
                backup_path(project_root, fs_name),
            )
            tx.on_rollback(pair.undo)
        logger.info(f"Extracted {pkg_label} to {extract_dir}")

        # -----
        # Step 6: Candidate record (the live lock is untouched until publication)
        # -----
        partial = pair is not None and bool(pair.skipped)
        if previous is None:
            record = LockedPackage(
                version=pkg.version, source=pkg.source, registry_url=registry_url,
                checksum=pkg.checksum, dependencies=deps,
            )
        else:
            record = previous.model_copy(deep=True)
            if not partial:
                record.version, record.source = pkg.version, pkg.source
                record.registry_url = registry_url
                record.checksum, record.dependencies = pkg.checksum, deps
        if harness is not None and pair is not None:
            finalize_harness_record(
                record, harness, pkg.version, pkg.source, pair,
                previous.version if previous is not None else None,
            )
        lock.packages[pkg.name] = record
        installed_names.append(pkg_label)
        logger.info(f"Installed {pkg_label}")

    logger.info(f"Installation complete: {len(installed_names)} packages installed")


def _cleanup(packages_dir: Path, keep_staging: bool = False) -> None:
    """Remove download and staging leftovers (staging stays if it holds recovery material)."""
    for name in (".downloads",) if keep_staging else (".downloads", ".staging"):
        leftover = packages_dir / name
        if leftover.exists():
            shutil.rmtree(leftover, ignore_errors=True)


################################################################################
#                                                                              #
# HELPER FUNCTIONS                                                             #
#                                                                              #
################################################################################


def _check_dependency_sources(
    manifest: PackageManifest, router: RegistryRouter, sources: dict[str, str]
) -> None:
    """Stop if a dependency with an explicit registry was resolved from another one.

    Registry metadata may list dependencies without their registry, so the
    package's own manifest has the last word.
    """
    for dep, registry in manifest.dependency_registries.items():
        expected = router.source_for(dep, registry).name
        actual = sources.get(dep)
        if actual != expected:
            raise RegistryError(
                "AAM_DEPENDENCY_SOURCE",
                f"{manifest.name} needs {dep} from registry '{expected}', "
                f"but it was resolved from '{actual or 'nowhere'}'.",
            )


def _registry_url(source_name: str, config: AamConfig) -> str | None:
    source = config.get_registry_by_name(source_name)
    return canonical_registry_url(source.url) if source is not None else None


def _get_registry(source_name: str, config: AamConfig) -> Registry:
    """Get a registry instance by name from the config.

    Args:
        source_name: Registry name.
        config: AAM configuration.

    Returns:
        Registry instance.

    Raises:
        ValueError: If the registry is not configured.
    """
    source = config.get_registry_by_name(source_name)
    if source is None:
        raise ValueError(
            f"Registry '{source_name}' not found. "
            "Run 'aam registry list' to see configured registries."
        )
    return create_registry(source)


def _deploy_package(
    package_dir: Path,
    adapter: PlatformAdapter,
) -> None:
    """Deploy all artifacts from an extracted package.

    Args:
        package_dir: Path to the extracted package directory.
        adapter: Platform adapter for deployment.
    """
    deploy_package_files(package_dir, adapter)
