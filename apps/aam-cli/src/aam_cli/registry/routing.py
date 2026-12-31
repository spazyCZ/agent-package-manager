"""Which registry a package comes from.

Every package has exactly one source, chosen in this order:

1. an explicit registry (``--registry``, or ``registry`` on a dependency);
2. the registry whose ``scopes`` contain the package's scope;
3. the default registry.

There is no fallback: when the chosen registry does not have the package, the
request fails instead of trying a same-named package somewhere else.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import logging

from aam_cli.core.config import AamConfig, RegistrySource
from aam_cli.core.workspace import LockedPackage
from aam_cli.registry.base import Registry
from aam_cli.registry.errors import RegistryError
from aam_cli.registry.factory import create_registry
from aam_cli.utils.naming import parse_package_name

################################################################################
#                                                                              #
# LOGGING                                                                      #
#                                                                              #
################################################################################

logger = logging.getLogger(__name__)

################################################################################
#                                                                              #
# ROUTER                                                                       #
#                                                                              #
################################################################################


class RegistryRouter:
    """Chooses the single source of each package and reuses registry clients."""

    def __init__(self, config: AamConfig) -> None:
        self._config = config
        self._clients: dict[str, Registry] = {}

    def source_for(self, name: str, registry: str | None = None) -> RegistrySource:
        """The configured registry *name* must come from.

        Args:
            name: Full package name.
            registry: Explicit registry: a configured name or a registry URL.

        Raises:
            RegistryError: If no registry, or not the requested one, is configured.
        """
        if registry:
            return self._explicit(name, registry)
        scope, _ = parse_package_name(name)
        if scope:
            for source in self._config.registries:
                if f"@{scope}" in source.scopes:
                    return source
        default = self._config.get_default_registry()
        if default is None:
            raise RegistryError(
                "AAM_REGISTRY_NOT_CONFIGURED",
                "No registries configured. Run 'aam registry init' or 'aam registry add'.",
            )
        return default

    def _explicit(self, name: str, registry: str) -> RegistrySource:
        by_name = self._config.get_registry_by_name(registry)
        if by_name is not None:
            return by_name
        by_url = self._config.get_registry_by_url(registry) if "://" in registry else None
        if by_url is not None:
            return by_url
        raise RegistryError(
            "AAM_REGISTRY_NOT_FOUND",
            f"'{name}' must come from registry '{registry}', which is not configured. "
            "Add it with 'aam registry add'.",
        )

    def locked_source(self, record: LockedPackage) -> RegistrySource | None:
        """The configured registry an installed package came from, if there is one."""
        return self._config.get_locked_registry(record.source, record.registry_url)

    def client_for(self, name: str, registry: str | None = None) -> Registry:
        """Registry client for *name*; see :meth:`source_for`."""
        source = self.source_for(name, registry)
        if source.name not in self._clients:
            self._clients[source.name] = create_registry(source)
        logger.debug(f"Source of '{name}': registry '{source.name}'")
        return self._clients[source.name]
