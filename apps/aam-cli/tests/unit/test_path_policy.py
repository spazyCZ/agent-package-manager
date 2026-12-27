# ruff: noqa: F811
"""One portable relative-path policy; confinement of the workspace, cache, extraction and lock paths."""

import io
import shutil
import tarfile
from pathlib import Path

import pytest

from aam_cli.core.safepath import UnsafePathError, ensure_inside, validate_key
from aam_cli.core.workspace import LockFile, write_lock_file
from aam_cli.utils.archive import extract_archive
from tests.registry_stub import StubRegistry
from tests.unit.test_update_command import (  # noqa: F401  (fixtures)
    NAME,
    SKILL_CLAUDE,
    aam,
    project,
    stub,
)

BAD_PATHS = [
    "C:/x", "c:x", "C:", "a/C:/x", "x:stream", "a/b:ads", "//server/share/x", "\\\\server\\share",
    "CON", "con.txt", "a/NUL", "a/aux.md", "COM1", "lpt9.txt", "trailing.", "trail ", "a/dir./f",
    "a<b", 'a"b', "a|b", "a?b", "a*b", "a\tb",
]
GOOD_PATHS = ["AGENTS.md", ".claude/skills/x/SKILL.md", "content.md", "console/x", "a-b_c.d/e", "COM10/x", "x.con"]


@pytest.mark.parametrize("key", BAD_PATHS)
def test_keys_reject_windows_drives_streams_and_reserved_names_on_every_platform(key: str) -> None:
    with pytest.raises(UnsafePathError):
        validate_key(key)


@pytest.mark.parametrize("key", GOOD_PATHS)
def test_ordinary_keys_pass(key: str) -> None:
    validate_key(key)


def test_section_part_may_contain_a_colon() -> None:
    validate_key("CLAUDE.md#instruction:style")
    with pytest.raises(UnsafePathError):
        validate_key("C:/CLAUDE.md#instruction:style")


def make(tmp_path: Path, names: list[str]) -> Path:
    path = tmp_path / "a.aam"
    with tarfile.open(path, "w:gz") as tar:
        for n in names:
            info = tarfile.TarInfo(n)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
    return path


@pytest.mark.parametrize("name", ["C:/x", "a/C:/x", "x:stream", "CON", "a/aux.md", "trailing.", "a/b:c"])
def test_extractor_applies_the_same_policy(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError):
        extract_archive(make(tmp_path, [name]), tmp_path / "out")
    assert not (tmp_path / "out").exists()


class TestExtractionAncestors:
    def test_an_existing_symlinked_ancestor_inside_the_destination_is_refused(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        dest = tmp_path / "dest"
        dest.mkdir()
        (dest / "skills").symlink_to(outside)
        with pytest.raises(ValueError):
            extract_archive(make(tmp_path, ["skills/x.md"]), dest)
        assert list(outside.iterdir()) == []

    def test_a_symlinked_destination_is_refused(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        dest = tmp_path / "dest"
        dest.symlink_to(outside)
        with pytest.raises(ValueError):
            extract_archive(make(tmp_path, ["x.md"]), dest)
        assert list(outside.iterdir()) == []

    def test_a_symlinked_destination_parent_is_refused(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (tmp_path / "linked").symlink_to(outside)
        with pytest.raises(ValueError):
            extract_archive(make(tmp_path, ["x.md"]), tmp_path / "linked" / "dest", trusted_root=tmp_path)
        assert list(outside.iterdir()) == []


class TestWorkspaceConfinement:
    @pytest.mark.parametrize("link", [".aam", ".aam/packages", ".aam/aam-lock.yaml", ".aam/backups"])
    def test_install_refuses_a_linked_workspace_path_before_any_change(
        self, project: Path, tmp_path: Path, link: str
    ) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        target = project / link
        if link == ".aam":
            shutil.move(str(project / ".aam"), str(tmp_path / "moved-aam"))
            shutil.copytree(tmp_path / "moved-aam", outside, dirs_exist_ok=True)
        elif target.exists():
            shutil.rmtree(target) if target.is_dir() else target.unlink()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(outside if link != ".aam/aam-lock.yaml" else outside / "lock.yaml")
        before = sorted(p.name for p in outside.rglob("*"))
        code, out = aam("install", NAME, "--platform", "claude")
        assert code != 0
        assert "symlink" in out.lower()
        assert sorted(p.name for p in outside.rglob("*")) == before
        assert not (project / SKILL_CLAUDE).exists()

    def test_lock_writer_refuses_a_linked_parent(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        proj = tmp_path / "p"
        proj.mkdir()
        (proj / ".aam").symlink_to(outside)
        with pytest.raises(UnsafePathError):
            write_lock_file(LockFile(), proj)
        assert list(outside.iterdir()) == []

    def test_update_refuses_a_linked_packages_dir(self, project: Path, stub: StubRegistry, tmp_path: Path) -> None:
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        stub.add(NAME, "1.1.0")
        outside = tmp_path / "outside"
        outside.mkdir()
        packages = project / ".aam" / "packages"
        shutil.move(str(packages), str(tmp_path / "packages-moved"))
        packages.symlink_to(outside)
        code, out = aam("update")
        assert code != 0
        assert "symlink" in out.lower()
        assert list(outside.iterdir()) == []
        assert "1.0.0" in (project / SKILL_CLAUDE).read_text()

    def test_ensure_inside_still_allows_a_plain_new_path(self, tmp_path: Path) -> None:
        assert ensure_inside(tmp_path, "a/b/c.txt") == tmp_path.resolve() / "a/b/c.txt"
