"""Registry factory — instantiate registries from configuration.

Provides a single entry point for creating registry instances from
``RegistrySource`` config objects.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import logging
import os

from aam_cli.core.config import RegistrySource
from aam_cli.registry.base import Registry
from aam_cli.registry.local import LocalRegistry
from aam_cli.utils.paths import parse_file_url

################################################################################
#                                                                              #
# LOGGING                                                                      #
#                                                                              #
################################################################################

# Initialize logger for this module
logger = logging.getLogger(__name__)

################################################################################
#                                                                              #
# FACTORY FUNCTION                                                             #
#                                                                              #
################################################################################


def resolve_token(source: RegistrySource) -> str | None:
    """Find the token for a registry: ``token_env``, then ``token``, then ``aam login``."""
    if source.token_env:
        value = os.environ.get(source.token_env, "")
        if value:
            return value
        logger.warning(f"Environment variable {source.token_env} is empty or unset")
    if source.token is not None and source.token.get_secret_value():
        return source.token.get_secret_value()
    from aam_cli.commands.auth import get_token

    return get_token(source.url)


def create_registry(source: RegistrySource) -> Registry:
    """Create a registry instance from a configuration source.

    Args:
        source: Registry source configuration.

    Returns:
        A :class:`Registry` implementation instance.

    Raises:
        ValueError: If the registry type is not supported.
    """
    logger.debug(
        f"Creating registry: name='{source.name}', type='{source.type}', url='{source.url}'"
    )

    if source.type == "local":
        local_path = parse_file_url(source.url)
        return LocalRegistry(name=source.name, root=local_path)

    if source.type == "http":
        from aam_cli.registry.http import HttpRegistry

        return HttpRegistry(
            name=source.name,
            url=source.url,
            token=resolve_token(source),
            organization=source.organization,
            organization_header=source.organization_header,
        )

    # -----
    # Unsupported types raise immediately — no fallbacks
    # -----
    raise ValueError(
        f"Unsupported registry type '{source.type}'. "
        "Supported types: 'local', 'http'."
    )
