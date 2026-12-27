"""``aam login``: store a token for a registry."""

import logging
import os

import click
from rich.console import Console

from aam_cli.commands.auth import set_token
from aam_cli.commands.auth.resolve import resolve_registry_url

logger = logging.getLogger(__name__)


@click.command()
@click.option("--registry", required=True, help="Registry name (from 'aam registry list') or URL")
@click.option(
    "--token-env",
    default=None,
    help="Read the token from this environment variable instead of prompting",
)
@click.pass_context
def login(ctx: click.Context, registry: str, token_env: str | None) -> None:
    """Store an API token for a registry.

    The token is read from a hidden prompt (or from --token-env) and saved
    in ~/.aam/auth.json with mode 0600. It is never passed on the command line.
    """
    console: Console = ctx.obj["console"]
    url = resolve_registry_url(registry)

    if token_env:
        token = os.environ.get(token_env, "")
        if not token:
            console.print(f"[red]Error:[/red] Environment variable {token_env} is empty or unset")
            ctx.exit(1)
            return
    else:
        token = click.prompt("API token", hide_input=True)

    set_token(url, token.strip())
    console.print(f"[green]✓[/green] Token stored for {url}")
