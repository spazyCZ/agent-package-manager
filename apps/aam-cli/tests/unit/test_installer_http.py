"""Installing from an HTTP registry: verification, staging, rollback (AC-1, AC-2)."""

import os
from pathlib import Path

import httpx
import pytest

from aam_cli.adapters.factory import create_adapter
from aam_cli.core.config import AamConfig, RegistrySource
from aam_cli.core.installer import install_packages
from aam_cli.core.resolver import resolve_dependencies
from aam_cli.core.workspace import read_lock_file
from aam_cli.registry.errors import ChecksumMismatchError
from aam_cli.registry.http import HttpRegistry
from tests.registry_stub import StubRegistry

URL = "https://registry.example.com"


@pytest.fixture
def stub() -> StubRegistry:
    s = StubRegistry()
    s.add("@acme/hello", "1.0.0")
    return s


@pytest.fixture
def wired(stub: StubRegistry, monkeypatch: pytest.MonkeyPatch) -> AamConfig:
    transport = httpx.MockTransport(stub)
    real_init = HttpRegistry.__init__

    def init(self: HttpRegistry, *a: object, **kw: object) -> None:
        kw["transport"] = transport
        real_init(self, *a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(HttpRegistry, "__init__", init)
    return AamConfig(registries=[RegistrySource(name="r", url=URL, type="http")])


def run(config: AamConfig, project: Path, platform: str = "claude") -> list[str]:
    registries = [HttpRegistry(r.name, r.url) for r in config.registries]
    resolved = resolve_dependencies([("@acme/hello", "*")], registries)
    adapter = create_adapter(platform, project)
    return install_packages(resolved, adapter, config, project)


def tree(project: Path) -> list[str]:
    return sorted(
        str(p.relative_to(project)) for p in project.rglob("*") if p.is_file()
    )


def test_install_deploys_and_records_checksum(wired: AamConfig, tmp_path: Path) -> None:
    assert run(wired, tmp_path) == ["@acme/hello@1.0.0"]
    assert (tmp_path / ".claude/skills/hello/SKILL.md").read_text() == "# hello 1.0.0\n"
    rec = read_lock_file(tmp_path).packages["@acme/hello"]
    assert rec.version == "1.0.0" and rec.source == "r"
    assert rec.checksum.startswith("sha256:")


@pytest.mark.parametrize("flag", ["tamper_header", "tamper_body", "omit_header"])
def test_bad_checksum_leaves_nothing(
    wired: AamConfig, stub: StubRegistry, tmp_path: Path, flag: str
) -> None:
    setattr(stub, flag, True)
    with pytest.raises(ChecksumMismatchError):
        run(wired, tmp_path)
    assert [f for f in tree(tmp_path) if not f.startswith(".aam/")] == []
    assert not (tmp_path / ".aam" / "packages" / ".downloads").exists()
    assert read_lock_file(tmp_path).packages == {}
    assert list((tmp_path / ".aam" / "packages").iterdir()) == []


def test_failure_during_deploy_restores_project(
    wired: AamConfig, stub: StubRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub.add("@acme/hello", "1.0.0", files={
        "skills/hello/SKILL.md": "# hello\n", "skills/hello/extra.md": "more\n",
    })
    (tmp_path / "CLAUDE.md").write_text("mine\n")
    import aam_cli.core.update as inst

    real_apply = inst.apply_entries

    def boom(*a: object, **k: object) -> None:
        # Fail after the first write by pretending the second write errors
        real = os.replace
        calls = {"n": 0}

        def flaky(src: object, dst: object) -> None:
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk full")
            real(src, dst)  # type: ignore[arg-type]

        monkeypatch.setattr(os, "replace", flaky)
        real_apply(*a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(inst, "apply_entries", boom)
    before = tree(tmp_path)
    with pytest.raises(OSError, match="disk full"):
        run(wired, tmp_path)
    monkeypatch.undo()
    assert tree(tmp_path) == before
    assert (tmp_path / "CLAUDE.md").read_text() == "mine\n"
    assert read_lock_file(tmp_path).packages == {}
