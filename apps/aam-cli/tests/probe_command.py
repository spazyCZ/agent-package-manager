"""A command that fails with a message containing a registered secret (tests only)."""

import click

from aam_cli.registry.errors import RegistryError

SECRET = "SYNTHETIC-TOKEN-9f8e7d6c5b4a"


@click.command()
def probe() -> None:
    """Raise an error whose text holds the secret in an unredacted subclass message."""
    err = RegistryError("AAM_X", "placeholder")
    err.args = (f"[AAM_X] leaked {SECRET}",)
    err.message = f"leaked {SECRET}"
    raise err
