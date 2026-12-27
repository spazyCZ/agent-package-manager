"""``aam whoami``: show which credential a registry would receive."""

import click
from rich.console import Console

from aam_cli.commands.auth import get_token, mask_token
from aam_cli.commands.auth.resolve import resolve_registry_url


@click.command()
@click.option("--registry", required=True, help="Registry name or URL")
@click.pass_context
def whoami(ctx: click.Context, registry: str) -> None:
    """Show whether a token is stored for a registry (masked)."""
    console: Console = ctx.obj["console"]
    url = resolve_registry_url(registry)
    token = get_token(url)
    if token:
        console.print(f"Logged in to [bold]{url}[/bold] (token {mask_token(token)})")
    else:
        console.print(f"No stored token for {url}")
