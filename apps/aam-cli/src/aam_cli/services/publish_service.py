"""Publish service for AAM.

Orchestrates package publishing to configured registries.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import logging
import tempfile
from pathlib import Path
from typing import Any

from aam_cli.core.config import RegistrySource, load_config
from aam_cli.core.manifest import PackageManifest, load_manifest
from aam_cli.registry.base import PublishReceipt
from aam_cli.registry.errors import RegistryError
from aam_cli.registry.factory import create_registry
from aam_cli.utils.archive import extract_archive
from aam_cli.utils.checksum import calculate_sha256

################################################################################
#                                                                              #
# LOGGING                                                                      #
#                                                                              #
################################################################################

logger = logging.getLogger(__name__)

################################################################################
#                                                                              #
# SERVICE FUNCTIONS                                                            #
#                                                                              #
################################################################################


def archive_file_name(manifest: PackageManifest) -> str:
    """File name that ``aam pkg pack`` gives to the archive of *manifest*."""
    prefix = f"{manifest.scope}-" if manifest.scope else ""
    return f"{prefix}{manifest.base_name}-{manifest.version}.aam"


def find_publishable_archive(pkg_path: Path, manifest: PackageManifest) -> Path:
    """The archive of the current version, checked against the manifest.

    A published version cannot be changed, so an archive of another version or
    package is refused instead of guessed at.

    Raises:
        ValueError: If there is no such archive or its content does not match.
    """
    archive = pkg_path / archive_file_name(manifest)
    if not archive.is_file():
        others = sorted(p.name for p in pkg_path.glob("*.aam"))
        hint = f" (found: {', '.join(others)})" if others else ""
        raise ValueError(
            f"[AAM_ARCHIVE_NOT_FOUND] No archive found for {manifest.name}@{manifest.version}"
            f"{hint}. Run 'aam pkg pack' first."
        )
    with tempfile.TemporaryDirectory() as tmp:
        extract_archive(archive, Path(tmp))
        try:
            packed = load_manifest(Path(tmp))
        except FileNotFoundError as exc:
            raise ValueError(f"[AAM_ARCHIVE_INVALID] {archive.name} has no manifest") from exc
    if (packed.name, packed.version) != (manifest.name, manifest.version):
        raise ValueError(
            f"[AAM_ARCHIVE_INVALID] {archive.name} contains {packed.name}@{packed.version}, "
            f"not {manifest.name}@{manifest.version}. Run 'aam pkg pack' again."
        )
    return archive


def publish_archive(
    source: RegistrySource, archive: Path, manifest: PackageManifest, tag: str = "latest"
) -> PublishReceipt | None:
    """Publish *archive* to one registry; an HTTP registry returns a receipt.

    Raises:
        ValueError: If the registry already has the version (local registry).
        RegistryError: If an HTTP registry refuses the upload.
    """
    if source.type == "http" and tag != "latest":
        raise RegistryError(
            "AAM_NOT_SUPPORTED", "Publishing to an HTTP registry supports only the 'latest' tag."
        )
    receipt = create_registry(source).publish(archive)
    if receipt is not None and (receipt.name, receipt.version) != (manifest.name, manifest.version):
        raise RegistryError(
            "AAM_REGISTRY_ERROR",
            f"The registry published {receipt.name}@{receipt.version} "
            f"instead of {manifest.name}@{manifest.version}",
        )
    return receipt


def publish_package(
    registry_name: str | None = None,
    tag: str = "latest",
    project_dir: Path | None = None,
) -> dict[str, Any]:
    """Publish a packed ``.aam`` archive to a configured registry.

    Must be run from (or pointed at) a directory containing the manifest
    and at least one ``.aam`` archive.

    Args:
        registry_name: Target registry name. Uses default if None.
        tag: Distribution tag (e.g., "latest", "beta").
        project_dir: Package directory. Defaults to cwd.

    Returns:
        PublishResult dict per data-model.md.

    Raises:
        ValueError: If no manifest, no archive, or registry errors.
    """
    logger.info(
        f"Publishing package: registry='{registry_name}', tag='{tag}'"
    )

    pkg_path = project_dir or Path.cwd()

    # -----
    # Step 1: Load manifest
    # -----
    try:
        manifest = load_manifest(pkg_path)
    except FileNotFoundError as exc:
        raise ValueError(
            "[AAM_MANIFEST_NOT_FOUND] No package.agent.json or aam.yaml found. "
            "Run 'aam init' or 'aam create-package' first."
        ) from exc

    # -----
    # Step 2: Find the .aam archive
    # -----
    archive_path = find_publishable_archive(pkg_path, manifest)

    # -----
    # Step 3: Get the target registry
    # -----
    config = load_config()

    if registry_name:
        reg_source = config.get_registry_by_name(registry_name)
        if not reg_source:
            raise ValueError(
                f"[AAM_REGISTRY_NOT_FOUND] Registry '{registry_name}' "
                f"not found. Run 'aam registry list'."
            )
    else:
        reg_source = config.get_default_registry()
        if not reg_source:
            raise ValueError(
                "[AAM_REGISTRY_NOT_CONFIGURED] No registries configured. "
                "Run 'aam registry init' to create one."
            )

    # -----
    # Step 4: Verify checksum
    # -----
    checksum = calculate_sha256(archive_path)

    # -----
    # Step 5: Publish
    # -----
    receipt = publish_archive(reg_source, archive_path, manifest, tag)

    archive_size = archive_path.stat().st_size

    logger.info(
        f"Published {manifest.name}@{manifest.version} "
        f"to registry '{reg_source.name}'"
    )

    return {
        "package_name": manifest.name,
        "version": manifest.version,
        "registry": reg_source.name,
        "archive_size": archive_size,
        "checksum": checksum,
        "listed": receipt.listed if receipt else True,
    }
