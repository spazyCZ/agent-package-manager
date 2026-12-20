"""Unit tests for scope-aware skill undeploy and skill platform tagging.

Covers review findings on the 009 skill-path work:
  - undeploy removes only the configured skill_scope root (Cursor, Codex),
    with the legacy ``~/.codex/skills/`` root cleaned only as a fallback;
  - uninstall passes the manifest's skill_scope to ``undeploy()``;
  - remote/source scans tag ``.github``/``.claude``/``.agents`` skills;
  - the ``claude`` platform alias matches ``claude-code`` skills.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from aam_cli.adapters.codex import CodexAdapter
from aam_cli.adapters.cursor import CursorAdapter
from aam_cli.core.installer import platform_deploy_config
from aam_cli.core.manifest import (
    ArtifactRef,
    ArtifactsDeclaration,
    PackageManifest,
    PlatformConfig,
)
from aam_cli.detection.scanner import scan_directory, scan_project
from aam_cli.services.package_service import uninstall_package

################################################################################
#                                                                              #
# HELPERS                                                                      #
#                                                                              #
################################################################################

_UTF8 = "utf-8"


def _make_skill(root: Path, name: str) -> Path:
    """Create ``root/<name>/SKILL.md`` and return the skill directory."""
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(f"# {name}\n", encoding=_UTF8)
    return skill_dir


def _codex(tmp_path: Path) -> CodexAdapter:
    """Create a CodexAdapter with home dirs redirected under tmp_path."""
    adapter = CodexAdapter(tmp_path / "project")
    adapter.codex_dir = tmp_path / "home" / ".codex"
    adapter.agents_user_dir = tmp_path / "home" / ".agents"
    return adapter


def _cursor(tmp_path: Path) -> CursorAdapter:
    """Create a CursorAdapter with the user dir redirected under tmp_path."""
    adapter = CursorAdapter(tmp_path / "project")
    adapter.cursor_user_dir = tmp_path / "home" / ".cursor"
    return adapter


def _manifest(platforms: dict[str, PlatformConfig]) -> PackageManifest:
    """Build a one-skill manifest with the given platform blocks."""
    return PackageManifest(
        name="demo-pkg",
        version="1.0.0",
        description="demo",
        artifacts=ArtifactsDeclaration(
            skills=[
                ArtifactRef(
                    name="shared-skill",
                    path="skills/shared-skill/",
                    description="s",
                )
            ]
        ),
        platforms=platforms,
    )


################################################################################
#                                                                              #
# CODEX UNDEPLOY SCOPE                                                         #
#                                                                              #
################################################################################


class TestCodexScopedUndeploy:
    """CodexAdapter.undeploy touches only the configured scope."""

    @pytest.mark.parametrize("kind", ["skill", "command"])
    def test_unit_project_scope_keeps_user_install(
        self, tmp_path: Path, kind: str
    ) -> None:
        """Project-scope undeploy leaves a same-named user install alone."""
        adapter = _codex(tmp_path)
        project = _make_skill(adapter.project_root / ".agents" / "skills", "dup")
        user = _make_skill(adapter.agents_user_dir / "skills", "dup")

        adapter.undeploy("dup", kind, {"skill_scope": "project"})

        assert not project.exists()
        assert user.is_dir()

    @pytest.mark.parametrize("kind", ["skill", "command"])
    def test_unit_user_scope_keeps_project_install(
        self, tmp_path: Path, kind: str
    ) -> None:
        """User-scope undeploy leaves a same-named project install alone."""
        adapter = _codex(tmp_path)
        project = _make_skill(adapter.project_root / ".agents" / "skills", "dup")
        user = _make_skill(adapter.agents_user_dir / "skills", "dup")

        adapter.undeploy("dup", kind, {"skill_scope": "user"})

        assert project.is_dir()
        assert not user.exists()

    def test_unit_no_config_defaults_to_project(self, tmp_path: Path) -> None:
        """Without config, undeploy uses the deploy default (project)."""
        adapter = _codex(tmp_path)
        project = _make_skill(adapter.project_root / ".agents" / "skills", "dup")
        user = _make_skill(adapter.agents_user_dir / "skills", "dup")

        adapter.undeploy("dup", "skill")

        assert not project.exists()
        assert user.is_dir()

    def test_unit_legacy_kept_when_scoped_install_exists(
        self, tmp_path: Path
    ) -> None:
        """Legacy ~/.codex/skills is not touched if the scoped root had it."""
        adapter = _codex(tmp_path)
        project = _make_skill(adapter.project_root / ".agents" / "skills", "dup")
        legacy = _make_skill(adapter.codex_dir / "skills", "dup")

        adapter.undeploy("dup", "skill", {"skill_scope": "project"})

        assert not project.exists()
        assert legacy.is_dir()

    def test_unit_legacy_removed_when_scoped_install_missing(
        self, tmp_path: Path
    ) -> None:
        """Legacy ~/.codex/skills is cleaned when the scoped root lacks it."""
        adapter = _codex(tmp_path)
        legacy = _make_skill(adapter.codex_dir / "skills", "old")

        adapter.undeploy("old", "skill", {"skill_scope": "user"})

        assert not legacy.exists()


################################################################################
#                                                                              #
# CURSOR UNDEPLOY SCOPE                                                        #
#                                                                              #
################################################################################


class TestCursorScopedUndeploy:
    """CursorAdapter.undeploy touches only the configured scope."""

    @pytest.mark.parametrize("kind", ["skill", "command"])
    @pytest.mark.parametrize(
        ("scope", "removed", "kept"),
        [("project", "project", "user"), ("user", "user", "project")],
    )
    def test_unit_scope_isolated(
        self, tmp_path: Path, kind: str, scope: str, removed: str, kept: str
    ) -> None:
        """Only the configured root's copy of a same-named skill is removed."""
        adapter = _cursor(tmp_path)
        dirs = {
            "project": _make_skill(adapter.cursor_dir / "skills", "dup"),
            "user": _make_skill(adapter.cursor_user_dir / "skills", "dup"),
        }

        adapter.undeploy("dup", kind, {"skill_scope": scope})

        assert not dirs[removed].exists()
        assert dirs[kept].is_dir()

    def test_unit_no_config_defaults_to_project(self, tmp_path: Path) -> None:
        """Without config, undeploy uses the deploy default (project)."""
        adapter = _cursor(tmp_path)
        project = _make_skill(adapter.cursor_dir / "skills", "dup")
        user = _make_skill(adapter.cursor_user_dir / "skills", "dup")

        adapter.undeploy("dup", "skill")

        assert not project.exists()
        assert user.is_dir()


################################################################################
#                                                                              #
# UNINSTALL PASSES SCOPE                                                       #
#                                                                              #
################################################################################


class TestUninstallPassesScope:
    """Uninstall derives undeploy config from the package manifest."""

    def test_unit_platform_deploy_config_reads_manifest(self) -> None:
        """platform_deploy_config uses platforms.<name>.skill_scope."""
        manifest = _manifest({"cursor": PlatformConfig(skill_scope="user")})
        assert platform_deploy_config(manifest, "cursor") == {
            "package_name": "demo-pkg",
            "skill_scope": "user",
        }

    def test_unit_platform_deploy_config_defaults_project(self) -> None:
        """A missing platform block defaults skill_scope to project."""
        manifest = _manifest({})
        assert platform_deploy_config(manifest, "codex")["skill_scope"] == "project"

    def test_unit_uninstall_service_passes_scope(self, tmp_path: Path) -> None:
        """uninstall_package passes the manifest skill_scope to undeploy."""
        manifest = _manifest({"cursor": PlatformConfig(skill_scope="user")})
        pkg_dir = tmp_path / ".aam" / "packages" / "demo-pkg"
        pkg_dir.mkdir(parents=True)

        lock = MagicMock()
        lock.packages = {"demo-pkg": MagicMock(dependencies={})}
        adapter = MagicMock()
        adapter.name = "cursor"

        with (
            patch(
                "aam_cli.services.package_service.read_lock_file",
                return_value=lock,
            ),
            patch("aam_cli.services.package_service.write_lock_file"),
            patch(
                "aam_cli.services.package_service.get_packages_dir",
                return_value=pkg_dir.parent,
            ),
            patch(
                "aam_cli.services.package_service.load_manifest_universal",
                return_value=manifest,
            ),
            patch(
                "aam_cli.services.package_service.CursorAdapter",
                return_value=adapter,
            ),
        ):
            uninstall_package("demo-pkg", project_dir=tmp_path)

        adapter.undeploy.assert_called_once_with(
            "shared-skill",
            "skill",
            {"package_name": "demo-pkg", "skill_scope": "user"},
        )


################################################################################
#                                                                              #
# SCANNER PLATFORM TAGGING                                                     #
#                                                                              #
################################################################################


class TestSkillPlatformTagging:
    """Local and remote scans tag skills under every platform root."""

    _ROOTS = {
        ".cursor/skills": ("cursor", ".cursor"),
        ".github/skills": ("copilot", ".github"),
        ".claude/skills": ("claude-code", ".claude"),
        ".agents/skills": ("codex", ".agents"),
        ".codex/skills": ("codex", ".codex"),
    }

    def _layout(self, root: Path) -> None:
        for rel in self._ROOTS:
            _make_skill(root / rel, rel.split("/")[0].lstrip(".") + "-skill")

    def test_unit_scan_directory_tags_all_roots(self, tmp_path: Path) -> None:
        """scan_directory (remote/source scans) tags each platform root."""
        self._layout(tmp_path)

        tags = {
            a.name: (a.platform, a.source_dir)
            for a in scan_directory(tmp_path)
            if a.type == "skill"
        }

        for rel, expected in self._ROOTS.items():
            name = rel.split("/")[0].lstrip(".") + "-skill"
            assert tags[name] == expected, rel

    def test_unit_scan_directory_requires_exact_root(self, tmp_path: Path) -> None:
        """A look-alike top dir (e.g. ``.cursorx``) is not tagged."""
        _make_skill(tmp_path / ".cursorx" / "skills", "lookalike")

        found = [a for a in scan_directory(tmp_path) if a.name == "lookalike"]

        assert len(found) == 1
        assert found[0].platform is None

    @pytest.mark.parametrize("alias", ["claude", "Claude", "claude-code"])
    def test_unit_scan_project_claude_alias(self, tmp_path: Path, alias: str) -> None:
        """--platform claude keeps .claude/skills artifacts (tagged claude-code)."""
        self._layout(tmp_path)

        names = {a.name for a in scan_project(tmp_path, platforms=[alias])}

        assert "claude-skill" in names
        assert "cursor-skill" not in names
