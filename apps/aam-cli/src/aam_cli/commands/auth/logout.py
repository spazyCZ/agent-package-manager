"""``aam logout``: forget the stored token of a registry."""

import click
from rich.console import Console

from aam_cli.commands.auth import remove_token
from aam_cli.commands.auth.resolve import resolve_registry_url


@click.command()
@click.option("--registry", required=True, help="Registry name or URL")
@click.pass_context
def logout(ctx: click.Context, registry: str) -> None:
    """Remove the stored token for a registry."""
    console: Console = ctx.obj["console"]
    url = resolve_registry_url(registry)
    if remove_token(url):
        console.print(f"[green]✓[/green] Token removed for {url}")
    else:
        console.print(f"No stored token for {url}")
