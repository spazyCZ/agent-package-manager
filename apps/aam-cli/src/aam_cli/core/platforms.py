"""The one list of harness (platform) names, and the one function that reads them.

Canonical names: ``claude-code``, ``codex``, ``copilot``, ``cursor``. The
older name ``claude`` is accepted as an alias wherever a name is read (flags,
config files, lock files, manifests) and is never written.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

from typing import Any

import click

################################################################################
#                                                                              #
# CONSTANTS                                                                    #
#                                                                              #
################################################################################

PLATFORMS: tuple[str, ...] = ("claude-code", "codex", "copilot", "cursor")
PLATFORM_ALIASES: dict[str, str] = {"claude": "claude-code"}

################################################################################
#                                                                              #
# NORMALIZATION                                                                #
#                                                                              #
################################################################################


def normalize_platform(name: str, strict: bool = True) -> str:
    """Return the canonical harness name for *name*.

    Args:
        name: A harness name or alias, any case.
        strict: If true an unknown name raises ``ValueError``; if false it is
            returned lower-cased and unchanged (used when loading files that
            may name a harness this version does not know).

    Returns:
        The canonical name.
    """
    key = name.strip().lower()
    key = PLATFORM_ALIASES.get(key, key)
    if key in PLATFORMS or not strict:
        return key
    raise ValueError(
        f"Unsupported platform '{name}'. Supported platforms: {', '.join(PLATFORMS)}"
    )


def normalize_platform_keys(mapping: dict[str, Any]) -> dict[str, Any]:
    """Return *mapping* with every harness key canonical (unknown keys kept)."""
    return {normalize_platform(k, strict=False): v for k, v in mapping.items()}


class PlatformParam(click.types.StringParamType):
    """Click type: accepts canonical names and aliases, yields the canonical name."""

    name = "platform"

    def __init__(self, extra: tuple[str, ...] = ()) -> None:
        self.extra = extra

    def get_metavar(self, param: click.Parameter, ctx: click.Context | None = None) -> str:
        return "[" + "|".join((*PLATFORMS, *self.extra)) + "]"

    def convert(
        self, value: Any, param: click.Parameter | None, ctx: click.Context | None
    ) -> str:
        text = str(value)
        if text.lower() in self.extra:
            return text.lower()
        try:
            return normalize_platform(text)
        except ValueError as exc:
            self.fail(str(exc), param, ctx)
