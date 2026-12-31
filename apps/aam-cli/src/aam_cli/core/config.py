"""AAM CLI configuration loading with 4-level precedence.

Precedence (highest → lowest):
  1. CLI flags (passed via ``overrides`` dict)
  2. Project config (``.aam/config.yaml``)
  3. Global config (``~/.aam/config.yaml``)
  4. Defaults (Pydantic model defaults)

Decision reference: plan.md Key Decision 6.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import logging
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, SecretStr, field_validator

from aam_cli.core.platforms import normalize_platform
from aam_cli.utils.paths import (
    get_global_config_path,
    get_project_config_path,
)
from aam_cli.utils.yaml_utils import dump_yaml, load_yaml_optional

################################################################################
#                                                                              #
# LOGGING                                                                      #
#                                                                              #
################################################################################

# Initialize logger for this module
logger = logging.getLogger(__name__)

################################################################################
#                                                                              #
# CONFIGURATION MODELS                                                         #
#                                                                              #
################################################################################


def canonical_registry_url(url: str) -> str:
    """The form of a registry URL that is recorded and compared.

    Credentials, query and fragment are dropped, so none of them can reach a
    lock file; scheme and host are lower case, a default port and a trailing
    slash are removed.
    """
    parts = urlsplit(url)
    scheme, host = parts.scheme.lower(), (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    if parts.port and parts.port != {"https": 443, "http": 80}.get(scheme):
        host = f"{host}:{parts.port}"
    return f"{scheme}://{host}{parts.path.rstrip('/')}"


class RegistrySource(BaseModel):
    """A configured registry source.

    ``token`` is a :class:`~pydantic.SecretStr`: it is masked in ``repr``,
    ``str``, ``model_dump`` and validation errors, and unwrapped only where
    the request is authenticated (:func:`aam_cli.registry.factory.resolve_token`)
    and when the configuration file is saved.
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    name: str
    url: str  # file:///path or https://...
    type: str = "local"  # local, git, http
    default: bool = False
    scopes: list[str] = []  # Package scopes that come from this registry, e.g. ["@acme"]

    @field_validator("scopes")
    @classmethod
    def _canonical_scopes(cls, v: list[str]) -> list[str]:
        from aam_cli.utils.naming import SCOPE_REGEX

        scopes = [f"@{s.removeprefix('@')}" for s in v]
        for scope in scopes:
            if not re.match(SCOPE_REGEX, scope[1:]):
                raise ValueError(f"Invalid scope '{scope}'")
        return list(dict.fromkeys(scopes))

    # -----
    # HTTP registry settings (all optional; 0.1.0 files load unchanged)
    # -----
    token_env: str | None = None  # Name of the env var holding the API token (preferred)
    token: SecretStr | None = None  # Token stored in the config file (discouraged)
    organization: str | None = None  # Optional organization selector
    organization_header: str = "X-Registry-Scope"  # Header that carries the selector


class SecurityConfig(BaseModel):
    """Security settings."""

    require_checksum: bool = True
    require_signature: bool = False
    on_signature_failure: str = "warn"  # warn, error, ignore


class AuthorConfig(BaseModel):
    """Author defaults for ``aam init``."""

    name: str | None = None
    email: str | None = None


class PublishConfig(BaseModel):
    """Publishing defaults."""

    default_scope: str = ""


class SourceEntry(BaseModel):
    """A registered remote git artifact source.

    Stores configuration for a single git repository that has been
    added as an artifact source via ``aam source add``.
    """

    name: str
    type: Literal["git"] = "git"
    url: str  # Clone URL (HTTPS or SSH)
    ref: str = "main"  # Git reference (branch, tag, commit)
    path: str = ""  # Subdirectory scan scope
    last_commit: str | None = None  # SHA of last fetched commit
    last_fetched: str | None = None  # ISO 8601 timestamp
    artifact_count: int | None = None  # Artifacts found in last scan
    default: bool = False  # True if AAM-shipped default source


class AamConfig(BaseModel):
    """Complete AAM configuration (merged global + project + CLI overrides).

    All fields have sensible defaults so the CLI works out-of-the-box
    with zero configuration.
    """

    model_config = ConfigDict(hide_input_in_errors=True, validate_assignment=True)

    default_platform: str = "cursor"
    active_platforms: list[str] = ["cursor"]
    registries: list[RegistrySource] = []
    security: SecurityConfig = SecurityConfig()
    author: AuthorConfig = AuthorConfig()
    publish: PublishConfig = PublishConfig()

    @field_validator("registries")
    @classmethod
    def _one_registry_per_scope(cls, v: list[RegistrySource]) -> list[RegistrySource]:
        owner: dict[str, str] = {}
        for source in v:
            for scope in source.scopes:
                if owner.setdefault(scope, source.name) != source.name:
                    raise ValueError(
                        f"Scope {scope} is mapped to both '{owner[scope]}' and '{source.name}'"
                    )
        return v

    @field_validator("default_platform")
    @classmethod
    def _canonical_default_platform(cls, v: str) -> str:
        """Accept the ``claude`` alias; the canonical name is what gets written."""
        return normalize_platform(v, strict=False)

    @field_validator("active_platforms")
    @classmethod
    def _canonical_active_platforms(cls, v: list[str]) -> list[str]:
        return [normalize_platform(p, strict=False) for p in v]

    # -----
    # Source management fields (spec 003)
    # -----
    sources: list[SourceEntry] = []  # Registered remote git sources
    removed_defaults: list[str] = []  # Names of removed default sources

    # -----
    # Helper methods
    # -----

    def get_default_registry(self) -> RegistrySource | None:
        """Return the default registry, or the first one if none is default.

        Returns:
            The default ``RegistrySource``, or ``None`` if no registries
            are configured.
        """
        for reg in self.registries:
            if reg.default:
                return reg
        # Fallback to first registry if available
        if self.registries:
            return self.registries[0]
        return None

    def get_registry_by_name(self, name: str) -> RegistrySource | None:
        """Find a registry by its user-defined name.

        Args:
            name: Registry name to look up.

        Returns:
            Matching ``RegistrySource`` or ``None``.
        """
        for reg in self.registries:
            if reg.name == name:
                return reg
        return None

    def get_registry_by_url(self, url: str) -> RegistrySource | None:
        """Find a registry by its URL."""
        wanted = canonical_registry_url(url)
        for reg in self.registries:
            if canonical_registry_url(reg.url) == wanted:
                return reg
        return None

    def get_locked_registry(self, name: str, url: str | None) -> RegistrySource | None:
        """The configured registry that a lock file record refers to.

        The recorded URL decides. The name decides only for older records without
        a URL and for file registries, whose path may differ between machines.
        """
        named = self.get_registry_by_name(name)
        if url is None:
            return named
        if named is not None and (
            canonical_registry_url(named.url) == canonical_registry_url(url)
            or (named.type == "local" and url.startswith("file://"))
        ):
            return named
        return self.get_registry_by_url(url)


################################################################################
#                                                                              #
# CONFIGURATION LOADING                                                        #
#                                                                              #
################################################################################


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge *override* into *base*, returning a new dict.

    Lists and non-dict values are replaced entirely by the override.
    Nested dicts are merged recursively.

    Args:
        base: Base dictionary (lower precedence).
        override: Override dictionary (higher precedence).

    Returns:
        Merged dictionary.
    """
    result = dict(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(
    project_dir: Path | None = None,
    overrides: dict[str, Any] | None = None,
) -> AamConfig:
    """Load configuration with 4-level precedence.

    Args:
        project_dir: Project root directory (for ``.aam/config.yaml``).
            Defaults to the current working directory.
        overrides: CLI flag overrides (highest precedence).

    Returns:
        Fully merged :class:`AamConfig` instance.
    """
    logger.info("Loading AAM configuration")

    # -----
    # Layer 4: Defaults (from Pydantic model)
    # -----
    merged: dict[str, Any] = {}

    # -----
    # Layer 3: Global config (~/.aam/config.yaml)
    # -----
    global_path = get_global_config_path()
    global_data = load_yaml_optional(global_path)
    if global_data:
        logger.debug(f"Loaded global config: {global_path}")
        merged = _deep_merge(merged, global_data)

    # -----
    # Layer 2: Project config (.aam/config.yaml)
    # -----
    project_path = get_project_config_path(project_dir)
    project_data = load_yaml_optional(project_path)
    if project_data:
        logger.debug(f"Loaded project config: {project_path}")
        merged = _deep_merge(merged, project_data)

    # -----
    # Layer 1: CLI flag overrides
    # -----
    if overrides:
        logger.debug(f"Applying CLI overrides: {list(overrides.keys())}")
        merged = _deep_merge(merged, overrides)

    # -----
    # Build the config model (Pydantic fills in defaults for missing keys)
    # -----
    config = AamConfig(**merged)

    logger.info(
        f"Config loaded: platform='{config.default_platform}', registries={len(config.registries)}"
    )
    return config


def save_global_config(config: AamConfig) -> None:
    """Save the configuration to the global config file.

    Only persists fields that differ from defaults, but for simplicity
    in v1 we write the full model.

    Args:
        config: Configuration to save.
    """
    global_path = get_global_config_path()
    logger.info(f"Saving global config: path='{global_path}'")

    data = config.model_dump(mode="json")
    # The masked dump would write "**********"; the file keeps the real token.
    for dumped, source in zip(data.get("registries", []), config.registries, strict=False):
        if source.token is not None:
            dumped["token"] = source.token.get_secret_value()
    has_token = any(r.token is not None for r in config.registries)
    dump_yaml(data, global_path, mode=0o600 if has_token else None)

    logger.info("Global config saved successfully")
