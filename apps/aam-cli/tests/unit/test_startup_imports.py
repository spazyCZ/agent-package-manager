"""`aam --version` must not import command code or heavy libraries (startup speed)."""

import json
import subprocess
import sys

import click
import pytest

from aam_cli.main import LAZY_COMMANDS, cli

HEAVY_PREFIXES = (
    "httpx",
    "rich",
    "yaml",
    "pydantic",
    "aam_cli.registry",
    "aam_cli.adapters",
    "aam_cli.core",
    "aam_cli.services",
    "aam_cli.commands",
    "aam_cli.converters",
    "aam_cli.detection",
)


def loaded_modules(*args: str) -> list[str]:
    code = (
        "import sys, json\n"
        "from aam_cli.main import cli\n"
        f"try:\n    cli({list(args)!r})\nexcept SystemExit:\n    pass\n"
        "print('\\n@@' + json.dumps(sorted(sys.modules)))\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True)
    return json.loads(out.stdout.split("\n@@", 1)[1])


def test_version_loads_no_heavy_modules() -> None:
    mods = loaded_modules("--version")
    offenders = sorted(m for m in mods if m.split(".")[0] in {"httpx", "rich", "yaml", "pydantic"}
                       or any(m == p or m.startswith(p + ".") for p in HEAVY_PREFIXES))
    assert offenders == []


def test_a_command_loads_only_its_own_module() -> None:
    mods = loaded_modules("whoami", "--help")
    assert "aam_cli.commands.auth" in mods
    assert "aam_cli.commands.install" not in mods
    assert "aam_cli.adapters" not in mods and "httpx" not in mods


@pytest.mark.parametrize("name", sorted(LAZY_COMMANDS))
def test_lazy_table_matches_command_names(name: str) -> None:
    cmd = cli.get_command(click.Context(cli), name)
    assert cmd is not None and cmd.name == name


def test_help_lists_sections_and_hides_aliases() -> None:
    from click.testing import CliRunner

    out = CliRunner().invoke(cli, ["--help"]).output
    assert "Package Management" in out and "update" in out
    assert "create-package" not in out
