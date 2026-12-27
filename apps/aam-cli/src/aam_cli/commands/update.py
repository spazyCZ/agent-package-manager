"""``aam update``: move registry packages to a newer version, safely.

A package/harness pair is updated only when none of the files the update
would change or remove was edited (or deleted) since the install. Otherwise
it is refused and the command exits non-zero; the other pairs are still
updated. ``--skip-modified`` updates only the clean files, ``--force`` saves
the user's versions under ``.aam/backups/`` and overwrites.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import json
import logging

import click
from rich.console import Console

from aam_cli.core.config import load_config
from aam_cli.core.platforms import PlatformParam
from aam_cli.core.update import Mode, refusing_changes
from aam_cli.registry.errors import RegistryError
from aam_cli.services.registry_update_service import (
    PackageReport,
    adopt_baseline,
    run_update,
)
from aam_cli.utils.paths import resolve_project_dir

################################################################################
#                                                                              #
# LOGGING                                                                      #
#                                                                              #
################################################################################

logger = logging.getLogger(__name__)

################################################################################
#                                                                              #
# OUTPUT                                                                       #
#                                                                              #
################################################################################

_STATUS_TEXT = {
    "updated": "[green]updated[/green]",
    "partial": "[yellow]updated (modified files skipped)[/yellow]",
    "refused": "[red]refused[/red]",
    "failed": "[red]failed[/red]",
    "planned": "[cyan]planned[/cyan]",
    "adopted": "[green]adopted[/green]",
    "up_to_date": "up to date",
}


def print_reports(console: Console, reports: list[PackageReport], dry_run: bool) -> None:
    """Print the plan (and outcome) of each package, with diffs of refused files."""
    if not reports:
        console.print("No registry packages installed.")
        return
    for r in reports:
        target = f" → {r.target}" if r.target and r.status == "update" else ""
        console.print(f"[bold cyan]{r.name}[/bold cyan] {r.installed}{target}  [dim]({r.registry})[/dim]")
        if r.status == "up_to_date":
            console.print("  up to date")
            continue
        if r.status != "update":
            console.print(f"  [yellow]{r.status}[/yellow]: {r.reason}")
            continue
        if r.reason:
            console.print(f"  [dim]{r.reason}[/dim]")
        for p in r.pairs:
            counts = {a: sum(1 for c in p.changes if c.action == a) for a in ("add", "change", "remove")}
            status = _STATUS_TEXT.get(p.status, p.status)
            if dry_run and refusing_changes(p.changes):
                status = "[red]would be refused[/red] without --skip-modified or --force"
            console.print(
                f"  [bold]{p.harness}[/bold]: {counts['add']} add, {counts['change']} change, "
                f"{counts['remove']} remove — {status}"
            )
            if p.message:
                console.print(f"    {p.message}")
            for c in p.changes:
                if c.state in ("modified", "missing", "untracked"):
                    console.print(f"    [red]{c.state}[/red] {c.key}")
                    diff = p.diffs.get(c.key)
                    if diff:
                        console.print(_indent(diff, "      "), markup=False, highlight=False, style="dim")
            if p.backup_dir:
                console.print(f"    your files were saved in {p.backup_dir}")


def _indent(text: str, pad: str) -> str:
    return "\n".join(pad + line for line in text.splitlines())


################################################################################
#                                                                              #
# COMMAND                                                                      #
#                                                                              #
################################################################################


@click.command()
@click.argument("packages", nargs=-1)
@click.option("--platform", "-p", type=PlatformParam(), default=None,
              help="Update one harness only (default: every recorded harness).")
@click.option("--to", "to_version", default=None, help="Move to this exact version.")
@click.option("--allow-major", is_flag=True, help="Allow a change of major version.")
@click.option("--dry-run", is_flag=True, help="Show the plan; change nothing.")
@click.option("--json", "output_json", is_flag=True, help="Machine-readable output.")
@click.option("--skip-modified", is_flag=True, help="Update clean files; leave edited files alone.")
@click.option("--force", "-f", is_flag=True,
              help="Overwrite edited files after saving them under .aam/backups/.")
@click.option("--adopt", is_flag=True,
              help="Record the files now on disk as the baseline; change no file.")
@click.option("--global", "-g", "is_global", is_flag=True, help="Use the global ~/.aam/ workspace.")
@click.pass_context
def update(
    ctx: click.Context,
    packages: tuple[str, ...],
    platform: str | None,
    to_version: str | None,
    allow_major: bool,
    dry_run: bool,
    output_json: bool,
    skip_modified: bool,
    force: bool,
    adopt: bool,
    is_global: bool,
) -> None:
    """Update registry packages to their newest allowed version.

    The default target is the registry's ``latest`` tag. Yanked versions are
    never chosen. Files you edited are never overwritten silently.

    Examples::

        aam update
        aam update @acme/review --dry-run
        aam update --skip-modified
        aam update @acme/review --force
        aam update @acme/review --adopt
    """
    console: Console = ctx.obj["console"]
    project_dir = resolve_project_dir(is_global)
    config = load_config(project_dir)
    names = list(packages) or None

    if skip_modified and force:
        raise click.UsageError("--skip-modified and --force exclude each other")
    if to_version and (not names or len(names) != 1):
        raise click.UsageError("--to needs exactly one package")
    mode: Mode = "force" if force else "skip" if skip_modified else "refuse"

    try:
        if adopt:
            adopted = 0
            for name in names or []:
                for pair in adopt_baseline(project_dir, name, config, platform):
                    adopted += 1
                    console.print(f"[green]✓[/green] {name} [{pair.harness}]: {pair.message}")
            if not names:
                raise click.UsageError("--adopt needs a package name")
            ctx.exit(0 if adopted else 1)
            return
        reports = run_update(
            project_dir, config, names, platform, to_version, allow_major, dry_run, mode
        )
    except RegistryError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        ctx.exit(1)
        return

    failed = (not dry_run) and any(r.failed for r in reports)
    if output_json:
        click.echo(json.dumps({"dry_run": dry_run, "packages": [r.as_dict() for r in reports]}, indent=2))
    else:
        print_reports(console, reports, dry_run)
        if failed:
            console.print(
                "\n[red]Some files were changed locally.[/red] Nothing was overwritten there. "
                "Use --skip-modified to update the other files, or --force to overwrite "
                "after saving your versions under .aam/backups/."
            )
    ctx.exit(1 if failed else 0)
