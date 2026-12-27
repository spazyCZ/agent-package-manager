"""Main entry point for AAM CLI.

Registers all CLI commands and configures the root Click group
with categorized help output using :class:`OrderedGroup`.

Reference: spec 004 US7, US8; research.md R1, R2.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import logging
from importlib import import_module
from typing import Any

import click

from aam_cli import __version__

################################################################################
#                                                                              #
# LOGGING                                                                      #
#                                                                              #
################################################################################

# Initialize logger for this module
logger = logging.getLogger(__name__)

################################################################################
#                                                                              #
# ORDERED GROUP                                                                #
#                                                                              #
################################################################################


# Command name -> "module:attribute". A command's module is imported only when
# that command is looked up, so `aam --version` loads no command code at all.
LAZY_COMMANDS: dict[str, str] = {
    "init": "aam_cli.commands.client_init:client_init",
    "install": "aam_cli.commands.install:install",
    "uninstall": "aam_cli.commands.uninstall:uninstall",
    "upgrade": "aam_cli.commands.upgrade:upgrade",
    "update": "aam_cli.commands.update:update",
    "outdated": "aam_cli.commands.outdated:outdated",
    "search": "aam_cli.commands.search:search",
    "list": "aam_cli.commands.list_packages:list_packages",
    "info": "aam_cli.commands.show_package:show_package",
    "verify": "aam_cli.commands.verify:verify",
    "diff": "aam_cli.commands.diff:diff_cmd",
    "pkg": "aam_cli.commands.pkg:pkg",
    "source": "aam_cli.commands.source:source",
    "config": "aam_cli.commands.config:config",
    "registry": "aam_cli.commands.registry:registry",
    "login": "aam_cli.commands.auth:login",
    "logout": "aam_cli.commands.auth:logout",
    "whoami": "aam_cli.commands.auth:whoami",
    "doctor": "aam_cli.commands.doctor:doctor",
    "convert": "aam_cli.commands.convert:convert",
    # Hidden, deprecated aliases
    "create-package": "aam_cli.commands.deprecated:deprecated_create_package",
    "validate": "aam_cli.commands.deprecated:deprecated_validate",
    "pack": "aam_cli.commands.deprecated:deprecated_pack",
    "publish": "aam_cli.commands.deprecated:deprecated_publish",
    "build": "aam_cli.commands.deprecated:deprecated_build",
}


class OrderedGroup(click.Group):
    """Click group that loads commands lazily and renders them in sections.

    Overrides ``format_commands()`` to render ``aam --help`` with
    labeled sections instead of a flat alphabetical list.

    The SECTIONS dict defines the display order. Commands not listed
    in any section (e.g., hidden deprecated aliases) are omitted.
    """

    SECTIONS: dict[str, list[str]] = {
        "Getting Started": ["init"],
        "Package Management": [
            "install",
            "uninstall",
            "upgrade",
            "update",
            "outdated",
            "search",
            "list",
            "info",
        ],
        "Package Integrity": ["verify", "diff"],
        "Package Authoring": ["pkg"],
        "Source Management": ["source"],
        "Configuration": ["config", "registry", "login", "logout", "whoami"],
        "Utilities": ["doctor", "convert"],
    }

    def list_commands(self, ctx: click.Context) -> list[str]:
        """Names of all commands, without importing any of them."""
        return sorted(set(self.commands) | set(LAZY_COMMANDS))

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        """Return a command, importing its module on first use."""
        cmd = self.commands.get(cmd_name)
        if cmd is None and cmd_name in LAZY_COMMANDS:
            module_name, _, attr = LAZY_COMMANDS[cmd_name].partition(":")
            cmd = getattr(import_module(module_name), attr)
            self.add_command(cmd, cmd_name)
        return cmd

    def invoke(self, ctx: click.Context) -> Any:
        """Run the command; registry errors print as ``Error: [CODE] message``."""
        try:
            return super().invoke(ctx)
        except (click.exceptions.Exit, click.ClickException, click.Abort):
            raise
        except Exception as exc:
            from aam_cli.core.safepath import UnsafePathError
            from aam_cli.registry.errors import RegistryError
            from aam_cli.utils.redaction import redact

            if isinstance(exc, RegistryError | UnsafePathError):
                raise click.ClickException(redact(str(exc))) from None
            raise

    def format_commands(
        self,
        ctx: click.Context,
        formatter: click.HelpFormatter,
    ) -> None:
        """Render commands grouped by section with labeled headers.

        Args:
            ctx: Click context.
            formatter: Click help formatter.
        """
        for section_name, cmd_names in self.SECTIONS.items():
            commands: list[tuple[str, click.Command]] = []
            for name in cmd_names:
                cmd = self.get_command(ctx, name)
                if cmd and not cmd.hidden:
                    commands.append((name, cmd))

            if commands:
                with formatter.section(section_name):
                    formatter.write_dl(
                        [
                            (name, cmd.get_short_help_str(limit=150))
                            for name, cmd in commands
                        ]
                    )


################################################################################
#                                                                              #
# CLI GROUP                                                                    #
#                                                                              #
################################################################################

def _get_console() -> Any:
    """The shared rich console, created on first use so rich is not imported at startup."""
    if "console" not in globals():
        from rich.console import Console

        globals()["console"] = Console()
    return globals()["console"]


def __getattr__(name: str) -> Any:
    """Module attribute ``console`` (kept for callers that import it)."""
    if name == "console":
        return _get_console()
    raise AttributeError(name)


@click.group(cls=OrderedGroup)
@click.version_option(version=__version__, prog_name="aam")
@click.option("-v", "--verbose", is_flag=True, help="Enable verbose output")
@click.pass_context
def cli(ctx: click.Context, verbose: bool) -> None:
    """AAM - Agent Package Manager.

    A package manager for AI agents, skills, and tools.
    """
    from rich.console import Console

    from aam_cli.utils.redaction import install_log_redaction, silence_http_library_logs

    ctx.ensure_object(dict)
    ctx.obj["verbose"] = verbose
    ctx.obj["console"] = _get_console()
    ctx.obj["err_console"] = Console(stderr=True)

    # -----
    # Configure logging level based on verbose flag
    # -----
    if verbose:
        logging.basicConfig(
            level=logging.DEBUG,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )
    else:
        logging.basicConfig(
            level=logging.WARNING,
            format="%(levelname)s: %(message)s",
        )
    install_log_redaction()
    silence_http_library_logs()


################################################################################
#                                                                              #
# ENTRY POINT                                                                  #
#                                                                              #
################################################################################

if __name__ == "__main__":
    cli()
