"""Resolve a ``--registry`` argument (configured name or URL) to a URL."""

from aam_cli.core.config import load_config


def resolve_registry_url(registry: str) -> str:
    """Return the URL for a configured registry name, else the argument itself."""
    source = load_config().get_registry_by_name(registry)
    return source.url if source else registry
