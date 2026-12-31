"""Dependency resolution using greedy BFS.

Resolves package dependencies by iterating a BFS queue, looking up the
best matching version for each dependency, and detecting conflicts.
No backtracking (v1 simplification — agent packages have shallow graphs).

Each package is looked up in exactly one registry
(:class:`~aam_cli.registry.routing.RegistryRouter`); there is no fallback to
another registry.

Decision reference: plan.md Key Decision 4.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import logging
from collections import deque
from collections.abc import Mapping

from pydantic import BaseModel

from aam_cli.core.version import find_best_match, parse_constraint, parse_version, version_matches
from aam_cli.core.workspace import LockedPackage
from aam_cli.registry.base import Registry, VersionInfo
from aam_cli.registry.errors import RegistryError
from aam_cli.registry.routing import RegistryRouter

################################################################################
#                                                                              #
# LOGGING                                                                      #
#                                                                              #
################################################################################

logger = logging.getLogger(__name__)

################################################################################
#                                                                              #
# RESOLVED PACKAGE MODEL                                                       #
#                                                                              #
################################################################################


class ResolvedPackage(BaseModel):
    """A package resolved during dependency resolution."""

    name: str
    version: str
    source: str  # Registry name
    checksum: str  # "sha256:<hex>"
    dependencies: dict[str, str] = {}
    keep: bool = False  # A dependency whose installed version already fits


class ResolutionError(RegistryError, ValueError):
    """The requested packages cannot be resolved."""


class PackageNotInRegistryError(ResolutionError):
    """The package does not exist in (or is hidden by) the registry it must come from."""

    package: str = ""


class DependencyConflictError(ResolutionError):
    """Two packages need incompatible versions or sources of the same package."""


################################################################################
#                                                                              #
# RESOLUTION                                                                   #
#                                                                              #
################################################################################


def resolve_dependencies(
    root_specs: list[tuple[str, str]],
    router: RegistryRouter,
    installed: Mapping[str, LockedPackage] | None = None,
    root_registry: str | None = None,
) -> list[ResolvedPackage]:
    """Resolve a set of root package specs and everything they depend on.

    Uses a greedy BFS algorithm:
      1. For each package in the queue, find the best matching version
      2. If already resolved and compatible, skip
      3. If conflict, raise a clear error
      4. Add the package's dependencies to the queue

    A dependency that is already installed from the right registry in a fitting
    version keeps that version.

    Args:
        root_specs: List of ``(name, constraint)`` tuples to install.
        router: Chooses the registry of each package.
        installed: Packages in the lock file.
        root_registry: Explicit registry for the root packages only.

    Returns:
        Resolved packages in the order they were requested, roots first.

    Raises:
        ResolutionError: If a package cannot be found or requirements conflict.
        RegistryError: If a registry refuses or fails a request.
    """
    logger.info(f"Resolving dependencies for {len(root_specs)} root packages")
    locked = installed or {}
    resolved_map: dict[str, ResolvedPackage] = {}
    requested: dict[str, str] = {}  # name -> who asked for it first

    # (package_name, constraint, explicit registry, requested_by); None = the user
    queue: deque[tuple[str, str, str | None, str | None]] = deque(
        (name, constraint, root_registry, None) for name, constraint in root_specs
    )

    while queue:
        name, constraint, explicit, parent = queue.popleft()
        who = parent or "the command line"
        registry = router.client_for(name, explicit)

        if name in resolved_map:
            _check_compatible(resolved_map[name], constraint, registry.name, who, requested[name])
            continue

        current = locked.get(name) if parent else None
        if current is not None and _installed_locally(current, registry.name):
            # The user put this package here from a directory or an archive.
            if not _matches(current.version, constraint):
                raise DependencyConflictError(
                    "AAM_DEPENDENCY_CONFLICT",
                    f"{who} needs {name} {constraint}, but {current.version} is installed "
                    "from a local directory or archive. Uninstall it first.",
                )
            continue
        if current is not None and not _same_source(current, registry.name, router):
            raise DependencyConflictError(
                "AAM_DEPENDENCY_CONFLICT",
                f"{who} needs {name} from registry '{registry.name}', but it is installed "
                f"from '{_source_label(current)}'. Uninstall it first.",
            )

        if current is not None and _matches(current.version, constraint):
            resolved, info = _keep_installed(name, current, registry)
        else:
            resolved, info = _resolve_from_registry(name, constraint, registry, who)
        resolved_map[name] = resolved
        requested[name] = who

        for dep_name, dep_constraint in info.dependencies.items():
            queue.append(
                (dep_name, dep_constraint, info.dependency_registries.get(dep_name), name)
            )

    _check_installed_dependents(resolved_map, locked)
    result = list(resolved_map.values())
    logger.info(f"Resolution complete: {len(result)} packages resolved")
    return result


################################################################################
#                                                                              #
# HELPERS                                                                      #
#                                                                              #
################################################################################


def _matches(version: str, constraint: str) -> bool:
    return version_matches(parse_version(version), parse_constraint(constraint))


def _installed_locally(current: LockedPackage, registry_name: str) -> bool:
    return (
        current.source == "local"
        and current.registry_url is None
        and registry_name != "local"
        and not current.source_name
    )


def _same_source(current: LockedPackage, registry_name: str, router: RegistryRouter) -> bool:
    """Whether an installed package came from the registry chosen now (by URL, not by name)."""
    if current.source_name:
        return False
    source = router.locked_source(current)
    return source is not None and source.name == registry_name


def _source_label(current: LockedPackage) -> str:
    if current.source_name:
        return current.source_name
    return f"{current.source} ({current.registry_url})" if current.registry_url else current.source


def _check_compatible(
    existing: ResolvedPackage, constraint: str, registry_name: str, who: str, first: str
) -> None:
    if existing.source != registry_name:
        raise DependencyConflictError(
            "AAM_DEPENDENCY_CONFLICT",
            f"'{existing.name}' is needed from two registries: '{existing.source}' (by {first}) "
            f"and '{registry_name}' (by {who}).",
        )
    if not _matches(existing.version, constraint):
        raise DependencyConflictError(
            "AAM_DEPENDENCY_CONFLICT",
            f"Dependency conflict for '{existing.name}': version {existing.version} "
            f"(chosen for {first}) does not satisfy '{constraint}' (needed by {who}).",
        )


def _check_installed_dependents(
    resolved_map: dict[str, ResolvedPackage], locked: Mapping[str, LockedPackage]
) -> None:
    """Refuse a version change that would break another installed package."""
    for owner, record in locked.items():
        if owner in resolved_map:
            continue
        for dep_name, constraint in record.dependencies.items():
            chosen = resolved_map.get(dep_name)
            if chosen is None or chosen.keep:
                continue
            if not _matches(chosen.version, constraint):
                raise DependencyConflictError(
                    "AAM_DEPENDENCY_CONFLICT",
                    f"{dep_name}@{chosen.version} does not satisfy '{constraint}', "
                    f"which the installed package {owner} needs.",
                )


def _keep_installed(
    name: str, current: LockedPackage, registry: Registry
) -> tuple[ResolvedPackage, VersionInfo]:
    try:
        info = registry.get_version(name, current.version)
    except KeyError:  # e.g. no longer offered by the registry
        info = VersionInfo(version=current.version, dependencies=current.dependencies)
    resolved = ResolvedPackage(
        name=name, version=current.version, source=registry.name,
        checksum=current.checksum, dependencies=info.dependencies, keep=True,
    )
    return resolved, info


def _resolve_from_registry(
    name: str, constraint: str, registry: Registry, who: str
) -> tuple[ResolvedPackage, VersionInfo]:
    """Best version of *name* in *registry*, the only place it may come from."""
    try:
        versions = registry.get_versions(name)
    except KeyError:
        error = PackageNotInRegistryError(
            "AAM_PACKAGE_NOT_FOUND",
            f"Package '{name}' (needed by {who}) was not found in registry '{registry.name}', "
            "or you have no access to it. Other registries are not searched; "
            "use --registry or map its scope with 'aam registry add --scope'.",
        )
        error.package = name
        raise error from None

    best = find_best_match(constraint, versions)
    if best is None:
        raise ResolutionError(
            "AAM_VERSION_NOT_FOUND",
            f"No version of '{name}' in registry '{registry.name}' satisfies '{constraint}' "
            f"(needed by {who}). Available: {', '.join(versions[:10]) or 'none'}.",
        )

    info = registry.get_version(name, best)
    resolved = ResolvedPackage(
        name=name, version=best, source=registry.name,
        checksum=info.checksum, dependencies=info.dependencies,
    )
    return resolved, info
