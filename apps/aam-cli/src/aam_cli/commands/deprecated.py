"""Hidden, deprecated top-level aliases; each forwards to its ``aam pkg`` command.

Loaded lazily, only when one of them is invoked. Scheduled for removal in v0.3.0.
"""

import click

from aam_cli.commands import build, create_package, publish
from aam_cli.commands.pack import pack
from aam_cli.commands.validate import validate
from aam_cli.utils.deprecation import print_deprecation_warning


@click.command("create-package", hidden=True)
@click.argument(
    "path",
    default=".",
    type=click.Path(exists=True, file_okay=False, resolve_path=True),
)
@click.option("--all", "include_all", is_flag=True)
@click.option("--type", "-t", "artifact_types", multiple=True)
@click.option("--platform", "-p", "platforms", multiple=True)
@click.option("--organize", default="copy")
@click.option("--include", "includes", multiple=True, type=click.Path())
@click.option("--include-as", default=None)
@click.option("--name", "pkg_name", default=None)
@click.option("--scope", "pkg_scope", default=None)
@click.option("--version", "pkg_version", default=None)
@click.option("--description", "pkg_description", default=None)
@click.option("--author", "pkg_author", default=None)
@click.option("--dry-run", is_flag=True)
@click.option("--output-dir", type=click.Path(file_okay=False, resolve_path=True), default=None)
@click.option("-y", "--yes", is_flag=True)
@click.option("--from-source", "from_source", default=None)
@click.option("--artifacts", "artifact_names", multiple=True)
@click.pass_context
def deprecated_create_package(ctx: click.Context, /, **kwargs: object) -> None:
    """(Deprecated) Use 'aam pkg create' instead."""
    print_deprecation_warning("aam create-package", "aam pkg create")
    ctx.invoke(create_package.create_package, **kwargs)


@click.command("validate", hidden=True)
@click.argument("path", default=".", type=click.Path(exists=True))
@click.pass_context
def deprecated_validate(ctx: click.Context, path: str) -> None:
    """(Deprecated) Use 'aam pkg validate' instead."""
    print_deprecation_warning("aam validate", "aam pkg validate")
    ctx.invoke(validate, path=path)


@click.command("pack", hidden=True)
@click.argument("path", default=".", type=click.Path(exists=True))
@click.pass_context
def deprecated_pack(ctx: click.Context, path: str) -> None:
    """(Deprecated) Use 'aam pkg pack' instead."""
    print_deprecation_warning("aam pack", "aam pkg pack")
    ctx.invoke(pack, path=path)


@click.command("publish", hidden=True)
@click.option("--registry", "registry_name", default=None)
@click.option("--tag", default="latest")
@click.option("--dry-run", is_flag=True)
@click.pass_context
def deprecated_publish(
    ctx: click.Context,
    registry_name: str | None,
    tag: str,
    dry_run: bool,
) -> None:
    """(Deprecated) Use 'aam pkg publish' instead."""
    print_deprecation_warning("aam publish", "aam pkg publish")
    ctx.invoke(publish.publish, registry_name=registry_name, tag=tag, dry_run=dry_run)


@click.command("build", hidden=True)
@click.option("--target", "-t", required=True)
@click.option("--output", "-o", default="dist", type=click.Path())
@click.pass_context
def deprecated_build(ctx: click.Context, target: str, output: str) -> None:
    """(Deprecated) Use 'aam pkg build' instead."""
    print_deprecation_warning("aam build", "aam pkg build")
    ctx.invoke(build.build, target=target, output=output)
