# ruff: noqa: F811
"""Round 3: static links at download/staging/swap paths, recovery across packages, first-install skips, link messages."""

import shutil
from pathlib import Path

import pytest

from aam_cli.core.workspace import read_lock_file
from tests.registry_stub import StubRegistry
from tests.unit.test_recovery import break_renames_to, old_package_copies
from tests.unit.test_update_command import (  # noqa: F401  (fixtures)
    NAME,
    SKILL_CLAUDE,
    aam,
    project,
    stub,
)

OTHER = "@acme/other"
PKGS = ".aam/packages"
LINK_DIR_PATHS = [f"{PKGS}/.downloads", f"{PKGS}/.staging", f"{PKGS}/.staging/acme--hello", f"{PKGS}/acme--hello"]
LINK_FILE_PATHS = [f"{PKGS}/.downloads/acme--hello-1.0.0.aam", f"{PKGS}/.downloads/.acme--hello-1.0.0.aam.part"]


def listing(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def plant_dir_link(project: Path, rel: str, outside: Path) -> None:
    link = project / rel
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_dir() and not link.is_symlink():
        shutil.rmtree(link)
    link.symlink_to(outside, target_is_directory=True)


class TestStaticLinksAtDownloadAndStagingPaths:
    @pytest.fixture
    def outside(self, tmp_path: Path) -> Path:
        d = tmp_path / "outside"
        (d / "acme--hello").mkdir(parents=True)
        (d / "acme--hello" / "keep.txt").write_text("keep")
        (d / "sentinel.txt").write_text("keep")
        return d

    @pytest.mark.parametrize("rel", LINK_DIR_PATHS)
    def test_install_refuses_a_linked_directory_and_changes_nothing_outside(
        self, project: Path, outside: Path, rel: str
    ) -> None:
        before = listing(outside)
        plant_dir_link(project, rel, outside)
        code, out = aam("install", NAME, "--platform", "claude")
        assert code != 0 and "symlink" in out.lower()
        assert listing(outside) == before
        assert not (project / SKILL_CLAUDE).exists()
        assert read_lock_file(project).packages == {}

    @pytest.mark.parametrize("rel", LINK_FILE_PATHS)
    def test_install_refuses_a_linked_download_file(self, project: Path, tmp_path: Path, rel: str) -> None:
        victim = tmp_path / "victim.bin"
        victim.write_bytes(b"keep")
        link = project / rel
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(victim)
        code, out = aam("install", NAME, "--platform", "claude")
        assert code != 0 and "symlink" in out.lower()
        assert victim.read_bytes() == b"keep"
        assert not (project / SKILL_CLAUDE).exists()

    @pytest.mark.parametrize("rel", LINK_DIR_PATHS)
    def test_update_refuses_a_linked_directory_and_changes_nothing_outside(
        self, project: Path, stub: StubRegistry, outside: Path, rel: str
    ) -> None:
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        stub.add(NAME, "1.1.0")
        before = listing(outside)
        if rel.endswith("acme--hello") and "staging" not in rel:
            shutil.move(str(project / rel), str(outside.parent / "moved-pkg"))
        plant_dir_link(project, rel, outside)
        code, out = aam("update")
        assert code != 0 and "symlink" in out.lower()
        assert listing(outside) == before
        assert "1.0.0" in (project / SKILL_CLAUDE).read_text()

    @pytest.mark.parametrize("rel", LINK_FILE_PATHS[:1] + [f"{PKGS}/.downloads/.acme--hello-1.1.0.aam.part"])
    def test_update_refuses_a_linked_download_file(
        self, project: Path, stub: StubRegistry, tmp_path: Path, rel: str
    ) -> None:
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        stub.add(NAME, "1.1.0")
        victim = tmp_path / "victim.bin"
        victim.write_bytes(b"keep")
        link = project / rel.replace("1.0.0", "1.1.0")
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(victim)
        code, _ = aam("update")
        assert code != 0
        assert victim.read_bytes() == b"keep"

    def test_the_partial_download_is_created_exclusively_and_without_following(
        self, tmp_path: Path, stub: StubRegistry
    ) -> None:
        import httpx

        from aam_cli.registry.http import HttpRegistry

        victim = tmp_path / "victim.bin"
        victim.write_bytes(b"keep")
        dest = tmp_path / "dl"
        dest.mkdir()
        (dest / ".acme--hello-1.0.0.aam.part").symlink_to(victim)
        reg = HttpRegistry("r", "https://registry.example.com", transport=httpx.MockTransport(stub))
        with pytest.raises(Exception, match="(?i)symlink"):
            reg.download(NAME, "1.0.0", dest)
        assert victim.read_bytes() == b"keep"

    def test_a_linked_download_directory_is_refused_by_the_client_itself(
        self, tmp_path: Path, stub: StubRegistry
    ) -> None:
        import httpx

        from aam_cli.registry.http import HttpRegistry

        outside = tmp_path / "outside"
        outside.mkdir()
        dest = tmp_path / "dl"
        dest.symlink_to(outside)
        reg = HttpRegistry("r", "https://registry.example.com", transport=httpx.MockTransport(stub))
        with pytest.raises(Exception, match="(?i)symlink"):
            reg.download(NAME, "1.0.0", dest)
        assert list(outside.iterdir()) == []


class TestRecoveryAcrossPackages:
    def test_a_later_package_does_not_run_after_an_incomplete_recovery(
        self, project: Path, stub: StubRegistry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub.add(OTHER, "1.0.0")
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        assert aam("install", OTHER, "--platform", "claude")[0] == 0
        stub.add(NAME, "1.1.0")
        stub.add(OTHER, "1.1.0")
        lock_before = (project / ".aam" / "aam-lock.yaml").read_bytes()
        heal = break_renames_to(monkeypatch, "acme--hello")
        code, out = aam("update")
        heal()
        assert code != 0
        assert "recover" in out.lower() and "stopped" in out.lower()
        assert old_package_copies(project), "A's old tree must survive although B would have run"
        assert (project / ".aam" / "aam-lock.yaml").read_bytes() == lock_before
        assert read_lock_file(project).packages[OTHER].version == "1.0.0"
        assert "1.0.0" in (project / ".claude/skills/other/SKILL.md").read_text()

    def test_the_next_invocation_still_refuses(self, project: Path, stub: StubRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
        stub.add(OTHER, "1.0.0")
        assert aam("install", NAME, "--platform", "claude")[0] == 0
        assert aam("install", OTHER, "--platform", "claude")[0] == 0
        stub.add(NAME, "1.1.0")
        heal = break_renames_to(monkeypatch, "acme--hello")
        aam("update")
        heal()
        code, out = aam("update")
        assert code != 0 and "recover" in out.lower()
        assert old_package_copies(project)


class TestInitialInstallWithSkipModified:
    def test_a_foreign_file_at_a_destination_stops_the_install_before_any_change(
        self, project: Path, stub: StubRegistry
    ) -> None:
        target = project / SKILL_CLAUDE
        target.parent.mkdir(parents=True)
        target.write_text("mine\n")
        before = listing(project)
        code, out = aam("install", NAME, "--platform", "claude", "--skip-modified")
        assert code != 0
        assert SKILL_CLAUDE in out
        assert "--force" in out and "--overwrite-modified" in out
        assert listing(project) == before
        assert read_lock_file(project).packages == {}

    def test_force_overwrite_modified_backs_up_and_installs(self, project: Path) -> None:
        target = project / SKILL_CLAUDE
        target.parent.mkdir(parents=True)
        target.write_text("mine\n")
        code, _ = aam("install", NAME, "--platform", "claude", "--force", "--overwrite-modified")
        assert code == 0
        assert "1.0.0" in target.read_text()
        assert [p.read_text() for p in (project / ".aam" / "backups").rglob("SKILL.md")] == ["mine\n"]

    def test_without_a_foreign_file_skip_modified_installs_normally(self, project: Path) -> None:
        assert aam("install", NAME, "--platform", "claude", "--skip-modified")[0] == 0
        assert read_lock_file(project).packages[NAME].version == "1.0.0"


class TestLinkedFolderMessage:
    def test_the_message_names_the_link_the_reason_and_the_planned_opt_in(
        self, project: Path, tmp_path: Path
    ) -> None:
        dotfiles = tmp_path / "dotfiles-claude"
        dotfiles.mkdir()
        (project / ".claude").symlink_to(dotfiles)
        code, out = aam("install", NAME, "--platform", "claude")
        flat = " ".join(out.split())
        packed = "".join(out.split())  # the console may wrap inside a long path
        assert code != 0
        assert ".claude is a symlink" in flat
        assert str(dotfiles) in packed
        assert "outside" in flat and "opt-in" in flat and "planned" in flat
        assert "Nothing was changed" in flat
        assert list(dotfiles.iterdir()) == []

    def test_a_linked_parent_deeper_in_the_tree_is_named_exactly(self, project: Path, tmp_path: Path) -> None:
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (project / ".claude").mkdir()
        (project / ".claude" / "skills").symlink_to(elsewhere)
        code, out = aam("install", NAME, "--platform", "claude")
        assert code != 0
        assert ".claude/skills is a symlink" in " ".join(out.split())
