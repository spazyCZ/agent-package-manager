# ruff: noqa: F811, ARG005
"""Install and update are transactions: any failure leaves files, package dirs and lock unchanged."""

import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from aam_cli.core.workspace import LockFile, read_lock_file, write_lock_file
from aam_cli.main import cli
from aam_cli.registry.errors import RegistryError
from tests.registry_stub import StubRegistry
from tests.unit.test_update_command import (  # noqa: F401  (fixtures)
    NAME,
    SKILL_CLAUDE,
    aam,
    project,
    stub,
)

OTHER = "@acme/other"


def snapshot(project: Path) -> dict[str, bytes]:
    """Every file of the project (except caches) with its bytes."""
    return {
        str(p.relative_to(project)): p.read_bytes()
        for p in sorted(project.rglob("*"))
        if p.is_file() and ".staging" not in p.parts and ".downloads" not in p.parts
    }


def no_leftovers(project: Path) -> None:
    packages = project / ".aam" / "packages"
    assert not (packages / ".staging").exists()
    assert not (packages / ".downloads").exists()
    assert not list(project.rglob("*.aam-tmp"))
    assert not list(project.rglob("aam-lock.yaml.*"))


class TestAtomicLockWriter:
    def test_failed_replace_keeps_old_bytes_and_leaves_no_temp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".aam").mkdir()
        write_lock_file(LockFile(), tmp_path)
        before = (tmp_path / ".aam" / "aam-lock.yaml").read_bytes()

        def boom(src: object, dst: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(os, "replace", boom)
        with pytest.raises(OSError):
            write_lock_file(LockFile(resolved_at="x"), tmp_path)
        monkeypatch.undo()
        assert (tmp_path / ".aam" / "aam-lock.yaml").read_bytes() == before
        assert sorted(p.name for p in (tmp_path / ".aam").iterdir()) == ["aam-lock.yaml", "packages"]

    def test_content_is_fsynced_before_replace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []
        real_fsync, real_replace = os.fsync, os.replace
        monkeypatch.setattr(os, "fsync", lambda fd: (calls.append("fsync"), real_fsync(fd))[1])
        monkeypatch.setattr(os, "replace", lambda a, b: (calls.append("replace"), real_replace(a, b))[1])
        write_lock_file(LockFile(), tmp_path)
        assert calls.index("fsync") < calls.index("replace")

    def test_temp_file_is_not_followed_through_a_symlink(self, tmp_path: Path) -> None:
        (tmp_path / ".aam").mkdir()
        victim = tmp_path / "victim.txt"
        victim.write_text("keep")
        for p in (".aam/aam-lock.yaml.tmp", ".aam/.aam-lock.yaml.tmp"):
            (tmp_path / p).symlink_to(victim)
        write_lock_file(LockFile(), tmp_path)
        assert victim.read_text() == "keep"


class TestInstallTransaction:
    def test_lock_write_failure_rolls_back_files_and_package_dir(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import aam_cli.core.installer as inst

        before = snapshot(project)

        def boom(*a: object, **k: object) -> None:
            raise OSError("lock write failed")

        monkeypatch.setattr(inst, "write_lock_file", boom)
        code, _ = aam("install", NAME, "--platform", "claude")
        assert code != 0
        assert snapshot(project) == before
        assert not (project / ".aam" / "packages" / "acme--hello").exists()
        no_leftovers(project)

    def test_manifest_failure_after_apply_rolls_back(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import aam_cli.core.installer as inst

        before = snapshot(project)

        def boom(*a: object, **k: object) -> None:
            raise ValueError("bad manifest")

        monkeypatch.setattr(inst, "load_manifest", boom)
        code, _ = aam("install", NAME, "--platform", "claude")
        assert code != 0
        assert snapshot(project) == before
        assert not (project / SKILL_CLAUDE).exists()

    def test_force_reinstall_failure_keeps_old_package_dir_and_lock(
        self, project: Path, stub: StubRegistry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import aam_cli.core.installer as inst

        assert aam("install", NAME, "--platform", "claude")[0] == 0
        before = snapshot(project)
        lock_before = (project / ".aam" / "aam-lock.yaml").read_bytes()
        monkeypatch.setattr(inst, "load_manifest", lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))
        code, _ = aam("install", NAME, "--platform", "claude", "--force")
        assert code != 0
        assert snapshot(project) == before
        assert (project / ".aam" / "aam-lock.yaml").read_bytes() == lock_before
        no_leftovers(project)

    def test_second_package_failure_rolls_back_the_first(
        self, project: Path, stub: StubRegistry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from aam_cli.adapters.factory import create_adapter
        from aam_cli.core.config import load_config
        from aam_cli.core.installer import install_packages
        from aam_cli.core.resolver import ResolvedPackage
        from aam_cli.registry.factory import create_registry

        stub.add(OTHER, "1.0.0")
        config = load_config(project)
        reg = create_registry(config.registries[0])
        real = type(reg).download

        def flaky(self: object, name: str, version: str, dest: Path) -> Path:
            if name == OTHER:
                raise RegistryError("AAM_REGISTRY_UNREACHABLE", "gone")
            return real(self, name, version, dest)  # type: ignore[arg-type]

        monkeypatch.setattr(type(reg), "download", flaky)
        before = snapshot(project)
        resolved = [
            ResolvedPackage(name=NAME, version="1.0.0", source="r", checksum=reg.get_version_checksum(NAME, "1.0.0")),
            ResolvedPackage(name=OTHER, version="1.0.0", source="r", checksum=""),
        ]
        with pytest.raises(RegistryError):
            install_packages(resolved, create_adapter("claude", project), config, project)
        assert snapshot(project) == before
        assert read_lock_file(project).packages == {}
        no_leftovers(project)


class TestUpdateTransaction:
    def installed(self, project: Path, stub: StubRegistry) -> None:
        stub.add(OTHER, "1.0.0")
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        assert aam("install", OTHER, "--platform", "claude")[0] == 0
        stub.add(NAME, "1.1.0")
        stub.add(OTHER, "1.1.0")

    def test_second_rename_failure_keeps_old_package_dir(
        self, project: Path, stub: StubRegistry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        stub.add(NAME, "1.1.0")
        before = snapshot(project)
        real = Path.rename

        def flaky(self: Path, target: Path) -> Path:
            if self.name == "package" and Path(target).name == "acme--hello":
                raise OSError("rename failed")
            return real(self, target)

        monkeypatch.setattr(Path, "rename", flaky)
        code, _ = aam("update")
        monkeypatch.undo()
        assert code != 0
        assert snapshot(project) == before
        no_leftovers(project)

    def test_metadata_failure_is_not_published_by_a_later_package(
        self, project: Path, stub: StubRegistry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.installed(project, stub)
        from aam_cli.registry.http import HttpRegistry

        real = HttpRegistry.get_version_checksum

        def flaky(self: HttpRegistry, name: str, version: str) -> str:
            if name == NAME and version == "1.1.0":
                raise RegistryError("AAM_REGISTRY_ERROR", "metadata failed")
            return real(self, name, version)

        monkeypatch.setattr(HttpRegistry, "get_version_checksum", flaky)
        hello_before = {k: v for k, v in snapshot(project).items() if "hello" in k and "lock" not in k}
        code, _ = aam("update")
        assert code != 0
        lock = read_lock_file(project)
        assert lock.packages[NAME].version == "1.0.0"
        assert lock.packages[NAME].harnesses["claude-code"].version == "1.0.0"
        assert lock.packages[OTHER].version == "1.1.0"
        assert {k: v for k, v in snapshot(project).items() if "hello" in k and "lock" not in k} == hello_before

    def test_lock_write_failure_restores_everything(
        self, project: Path, stub: StubRegistry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        stub.add(NAME, "1.1.0")
        before = snapshot(project)
        import aam_cli.services.registry_update_service as svc

        monkeypatch.setattr(svc, "write_lock_file", lambda *a, **k: (_ for _ in ()).throw(OSError("full")))
        code, _ = aam("update")
        assert code != 0
        assert snapshot(project) == before
        no_leftovers(project)


class TestPartialInstallRecord:
    def test_install_force_skip_modified_keeps_old_harness_version(
        self, project: Path, stub: StubRegistry
    ) -> None:
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        (project / SKILL_CLAUDE).write_text("mine\n")
        stub.add(NAME, "1.1.0")
        code, _ = aam("install", NAME, "--platform", "claude", "--force", "--skip-modified")
        assert code == 0
        rec = read_lock_file(project).packages[NAME]
        assert rec.harnesses["claude-code"].version == "1.0.0"
        assert rec.version == "1.0.0"
        assert (project / SKILL_CLAUDE).read_text() == "mine\n"
        assert aam("update", "--force")[0] == 0
        assert "1.1.0" in (project / SKILL_CLAUDE).read_text()


class TestPairRefusal:
    def test_modified_file_that_upstream_does_not_change_still_refuses_the_pair(
        self, project: Path, stub: StubRegistry
    ) -> None:
        stub.add(NAME, "1.0.0", files={"skills/hello/SKILL.md": "same\n", "skills/hello/b.md": "b1\n"})
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        (project / SKILL_CLAUDE).write_text("edited\n")
        stub.add(NAME, "1.1.0", files={"skills/hello/SKILL.md": "same\n", "skills/hello/b.md": "b2\n"})
        code, out = aam("update")
        assert code != 0
        assert (project / ".claude/skills/hello/b.md").read_text() == "b1\n"
        assert read_lock_file(project).packages[NAME].version == "1.0.0"

    def test_deleted_file_that_upstream_does_not_change_refuses_the_pair(
        self, project: Path, stub: StubRegistry
    ) -> None:
        stub.add(NAME, "1.0.0", files={"skills/hello/SKILL.md": "same\n", "skills/hello/b.md": "b1\n"})
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        (project / SKILL_CLAUDE).unlink()
        stub.add(NAME, "1.1.0", files={"skills/hello/SKILL.md": "same\n", "skills/hello/b.md": "b2\n"})
        assert aam("update")[0] != 0

    def test_skip_modified_still_updates_the_clean_files(
        self, project: Path, stub: StubRegistry
    ) -> None:
        stub.add(NAME, "1.0.0", files={"skills/hello/SKILL.md": "same\n", "skills/hello/b.md": "b1\n"})
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        (project / SKILL_CLAUDE).write_text("edited\n")
        stub.add(NAME, "1.1.0", files={"skills/hello/SKILL.md": "same\n", "skills/hello/b.md": "b2\n"})
        assert aam("update", "--skip-modified")[0] == 0
        assert (project / ".claude/skills/hello/b.md").read_text() == "b2\n"
        assert (project / SKILL_CLAUDE).read_text() == "edited\n"


def test_runner_import_is_used() -> None:
    assert CliRunner is not None and cli is not None


def two_files(a: str, b: str) -> dict[str, str]:
    return {"skills/hello/SKILL.md": a, "skills/hello/b.md": b}


B_FILE = ".claude/skills/hello/b.md"


class TestCompletenessOfPartialUpdates:
    def test_legacy_record_with_skip_modified_keeps_the_previous_version(
        self, project: Path, stub: StubRegistry
    ) -> None:
        import yaml

        assert aam("install", NAME, "--platform", "claude")[0] == 0
        lock = project / ".aam" / "aam-lock.yaml"
        data = yaml.safe_load(lock.read_text())
        del data["packages"][NAME]["harnesses"]  # an install made by an older AAM
        lock.write_text(yaml.safe_dump(data))
        (project / SKILL_CLAUDE).write_text("mine\n")
        stub.add(NAME, "1.1.0")
        code, _ = aam("install", NAME, "--platform", "claude", "--force", "--skip-modified")
        assert code == 0
        rec = read_lock_file(project).packages[NAME]
        assert rec.version == "1.0.0"
        assert rec.harnesses["claude-code"].version == "1.0.0"
        assert (project / SKILL_CLAUDE).read_text() == "mine\n"
        assert aam("update", "--force")[0] == 0
        assert read_lock_file(project).packages[NAME].version == "1.1.0"

    def test_an_edited_file_that_upstream_leaves_alone_keeps_the_pair_incomplete(
        self, project: Path, stub: StubRegistry
    ) -> None:
        stub.add(NAME, "1.0.0", files=two_files("same\n", "b1\n"))
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        (project / SKILL_CLAUDE).write_text("edited\n")
        stub.add(NAME, "1.1.0", files=two_files("same\n", "b2\n"))
        assert aam("update", "--skip-modified")[0] == 0
        rec = read_lock_file(project).packages[NAME]
        assert (project / B_FILE).read_text() == "b2\n"
        assert rec.harnesses["claude-code"].version == "1.0.0" and rec.version == "1.0.0"
        code, out = aam("outdated", "--json")
        assert '"outdated": true' in out
        assert aam("update", "--force")[0] == 0
        assert (project / SKILL_CLAUDE).read_text() == "same\n"
        assert read_lock_file(project).packages[NAME].version == "1.1.0"
        saved = list((project / ".aam" / "backups").rglob("SKILL.md"))
        assert [p.read_text() for p in saved] == ["edited\n"]

    def test_a_deleted_file_that_upstream_leaves_alone_keeps_the_pair_incomplete(
        self, project: Path, stub: StubRegistry
    ) -> None:
        stub.add(NAME, "1.0.0", files=two_files("same\n", "b1\n"))
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        (project / SKILL_CLAUDE).unlink()
        stub.add(NAME, "1.1.0", files=two_files("same\n", "b2\n"))
        assert aam("update", "--skip-modified")[0] == 0
        assert read_lock_file(project).packages[NAME].version == "1.0.0"
        assert aam("update", "--force")[0] == 0
        assert (project / SKILL_CLAUDE).read_text() == "same\n"
        assert read_lock_file(project).packages[NAME].version == "1.1.0"


class TestRemovedUpstreamAndDeletedLocally:
    def setup_versions(self, project: Path, stub: StubRegistry) -> None:
        stub.add(NAME, "1.0.0", files=two_files("a1\n", "b1\n"))
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        (project / SKILL_CLAUDE).unlink()
        stub.add(NAME, "1.1.0", files={"skills/hello/b.md": "b2\n"})

    def test_default_update_refuses_the_pair(self, project: Path, stub: StubRegistry) -> None:
        self.setup_versions(project, stub)
        lock_before = (project / ".aam" / "aam-lock.yaml").read_bytes()
        code, _ = aam("update")
        assert code != 0
        assert (project / B_FILE).read_text() == "b1\n"
        assert (project / ".aam" / "aam-lock.yaml").read_bytes() == lock_before

    def test_skip_modified_treats_the_vanished_file_as_resolved(self, project: Path, stub: StubRegistry) -> None:
        self.setup_versions(project, stub)
        assert aam("update", "--skip-modified")[0] == 0
        rec = read_lock_file(project).packages[NAME]
        assert (project / B_FILE).read_text() == "b2\n"
        assert rec.version == "1.1.0"
        assert SKILL_CLAUDE not in rec.harnesses["claude-code"].files
