# ruff: noqa: F811
"""Containment: nothing is written, read or deleted outside the project, whatever a package or a record says."""

import os
from pathlib import Path

import pytest
import yaml

from aam_cli.core.safepath import UnsafePathError, ensure_inside, validate_key
from aam_cli.core.update import _backup
from aam_cli.core.workspace import read_lock_file
from tests.registry_stub import StubRegistry
from tests.unit.test_update_command import (  # noqa: F401  (fixtures)
    NAME,
    SKILL_CLAUDE,
    aam,
    project,
    stub,
)


def tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()
    }


class TestKeys:
    @pytest.mark.parametrize("key", [
        "../x", "/abs", "a/../../x", "a//b", "a\\b", "", "a\x00b", ".",
        "CLAUDE.md#instruction:../../evil", "CLAUDE.md#instruction:/abs",
        "CLAUDE.md#../x", "CLAUDE.md#instruction:", "CLAUDE.md#Instruction:a b",
        "CLAUDE.md#instruction:a/../b",
    ])
    def test_bad_keys_are_rejected(self, key: str) -> None:
        with pytest.raises(UnsafePathError):
            validate_key(key)

    @pytest.mark.parametrize("key", [
        ".claude/skills/x/SKILL.md", "CLAUDE.md#instruction:style",
        "AGENTS.md#agent:@acme/helper", "CLAUDE.md#instruction:a.b-c_d",
    ])
    def test_good_keys_pass(self, key: str) -> None:
        validate_key(key)

    def test_ensure_inside_rejects_symlink_ancestor_and_final_link(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        root = tmp_path / "root"
        root.mkdir()
        (root / "linkdir").symlink_to(outside)
        (root / "d").mkdir()
        (root / "d" / "f").symlink_to(outside / "x")
        for rel in ("linkdir/a.txt", "linkdir/sub/a.txt", "d/f"):
            with pytest.raises(UnsafePathError):
                ensure_inside(root, rel)
        assert ensure_inside(root, "d/new.txt") == (root / "d" / "new.txt")


class TestSectionIdsFromPackages:
    def test_marker_with_traversal_is_rejected_before_any_change(
        self, project: Path, stub: StubRegistry, tmp_path: Path
    ) -> None:
        evil = "<!-- BEGIN AAM: ../../evil instruction -->\nx\n<!-- END AAM: ../../evil instruction -->\n"
        stub.add(NAME, "1.0.0", files={"skills/hello/SKILL.md": evil})
        before = tree(project)
        code, _ = aam("install", NAME, "--platform", "claude")
        assert code != 0
        assert tree(project) == before
        assert not (tmp_path / "evil").exists()


class TestRecordKeys:
    def test_tampered_record_key_never_touches_files_outside(
        self, project: Path, stub: StubRegistry, tmp_path: Path
    ) -> None:
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        victim = tmp_path / "victim.txt"
        victim.write_text("keep")
        lock = project / ".aam" / "aam-lock.yaml"
        data = yaml.safe_load(lock.read_text())
        files = data["packages"][NAME]["harnesses"]["claude-code"]["files"]
        files["../../victim.txt"] = "0" * 64
        lock.write_text(yaml.safe_dump(data))
        stub.add(NAME, "1.1.0")
        code, _ = aam("update", "--force")
        assert code != 0
        assert victim.read_text() == "keep"
        assert "1.0.0" in (project / SKILL_CLAUDE).read_text()
        assert read_lock_file(project).packages[NAME].version == "1.0.0"


class TestBackupNames:
    def test_section_id_becomes_one_filename_component(self, tmp_path: Path) -> None:
        project = tmp_path / "p"
        (project / "sub").mkdir(parents=True)
        (project / "CLAUDE.md").write_text(
            "<!-- BEGIN AAM: @acme/style instruction -->\nx\n<!-- END AAM: @acme/style instruction -->\n"
        )
        backup = project / ".aam" / "backups" / "pkg" / "t1"
        _backup(project, ["CLAUDE.md#instruction:@acme/style"], backup)
        files = [p for p in project.rglob("*") if p.is_file() and ".aam" in p.parts]
        assert len(files) == 1
        assert files[0].parent == backup

    def test_backup_refuses_a_symlinked_backup_root(self, tmp_path: Path) -> None:
        project = tmp_path / "p"
        outside = tmp_path / "outside"
        outside.mkdir()
        (project / ".aam").mkdir(parents=True)
        (project / ".aam" / "backups").symlink_to(outside)
        (project / "f.txt").write_text("mine")
        with pytest.raises(UnsafePathError):
            _backup(project, ["f.txt"], project / ".aam" / "backups" / "pkg" / "t1")
        assert list(outside.iterdir()) == []


class TestSymlinks:
    def test_symlinked_harness_dir_fails_before_any_change(
        self, project: Path, stub: StubRegistry, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (project / ".claude").symlink_to(outside)
        before = tree(project)
        code, _ = aam("install", NAME, "--platform", "claude")
        assert code != 0
        assert list(outside.iterdir()) == []
        assert tree(project) == before
        assert not (project / ".aam" / "packages" / "acme--hello").exists()

    def test_symlinked_backup_root_stops_force_update(
        self, project: Path, stub: StubRegistry, tmp_path: Path
    ) -> None:
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        (project / SKILL_CLAUDE).write_text("mine\n")
        outside = tmp_path / "outside"
        outside.mkdir()
        (project / ".aam" / "backups").symlink_to(outside)
        stub.add(NAME, "1.1.0")
        code, _ = aam("update", "--force")
        assert code != 0
        assert list(outside.iterdir()) == []
        assert (project / SKILL_CLAUDE).read_text() == "mine\n"

    def test_destination_that_is_a_symlink_is_refused(
        self, project: Path, stub: StubRegistry, tmp_path: Path
    ) -> None:
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        victim = tmp_path / "victim.txt"
        victim.write_text("keep")
        skill = project / SKILL_CLAUDE
        skill.unlink()
        skill.symlink_to(victim)
        stub.add(NAME, "1.1.0")
        code, _ = aam("update", "--force")
        assert code != 0
        assert victim.read_text() == "keep"

    def test_temp_file_name_is_not_predictable(self, project: Path, tmp_path: Path) -> None:
        victim = tmp_path / "victim.txt"
        victim.write_text("keep")
        d = project / ".claude" / "skills" / "hello"
        d.mkdir(parents=True)
        for name in (".SKILL.md.aam-tmp", "SKILL.md.aam-tmp", ".SKILL.md.tmp"):
            os.symlink(victim, d / name)
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        assert victim.read_text() == "keep"
