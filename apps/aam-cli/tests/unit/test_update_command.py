"""``aam update`` / ``aam outdated`` / ``aam upgrade`` for registry packages (AC-9..AC-14)."""

import json
from pathlib import Path

import httpx
import pytest
import yaml
from click.testing import CliRunner

from aam_cli.core.workspace import read_lock_file
from aam_cli.main import cli
from aam_cli.registry.http import HttpRegistry
from tests.registry_stub import StubRegistry

NAME = "@acme/hello"
SKILL_CLAUDE = ".claude/skills/hello/SKILL.md"
SKILL_CURSOR = ".cursor/skills/hello/SKILL.md"


@pytest.fixture
def stub() -> StubRegistry:
    s = StubRegistry()
    s.add(NAME, "1.0.0")
    return s


@pytest.fixture
def project(
    stub: StubRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    proj = tmp_path / "proj"
    (proj / ".aam").mkdir(parents=True)
    (proj / ".aam" / "config.yaml").write_text(
        yaml.safe_dump({"registries": [
            {"name": "r", "url": "https://registry.example.com", "type": "http", "default": True}
        ]})
    )
    monkeypatch.chdir(proj)
    transport = httpx.MockTransport(stub)
    real_init = HttpRegistry.__init__

    def init(self: HttpRegistry, *a: object, **kw: object) -> None:
        kw["transport"] = transport
        real_init(self, *a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(HttpRegistry, "__init__", init)
    return proj


def aam(*args: str) -> tuple[int, str]:
    r = CliRunner().invoke(cli, list(args))
    return r.exit_code, r.output


def install_two_harnesses() -> None:
    assert aam("install", NAME, "--platform", "claude")[0] == 0
    assert aam("install", NAME, "--platform", "cursor")[0] == 0


class TestRecord:
    def test_install_records_files_per_harness(self, project: Path) -> None:
        install_two_harnesses()
        rec = read_lock_file(project).packages[NAME]
        assert set(rec.harnesses) == {"claude-code", "cursor"}
        assert SKILL_CLAUDE in rec.harnesses["claude-code"].files
        assert SKILL_CURSOR in rec.harnesses["cursor"].files
        assert rec.harnesses["cursor"].version == "1.0.0"
        assert rec.harnesses["cursor"].registry == "r"
        assert len(rec.harnesses["cursor"].files[SKILL_CURSOR]) == 64

    def test_alias_flag_writes_canonical_name(self, project: Path) -> None:
        aam("install", NAME, "--platform", "claude")
        assert list(read_lock_file(project).packages[NAME].harnesses) == ["claude-code"]
        assert "claude-code" in (project / ".aam" / "aam-lock.yaml").read_text()


class TestUpdate:
    def test_clean_tree_updates_both(self, project: Path, stub: StubRegistry) -> None:
        install_two_harnesses()
        stub.add(NAME, "1.1.0")
        code, out = aam("update")
        assert code == 0, out
        assert "1.1.0" in (project / SKILL_CLAUDE).read_text()
        assert "1.1.0" in (project / SKILL_CURSOR).read_text()
        rec = read_lock_file(project).packages[NAME]
        assert rec.version == "1.1.0"
        assert {h.version for h in rec.harnesses.values()} == {"1.1.0"}
        assert aam("update")[0] == 0  # nothing left to do

    def test_modified_pair_refused_other_updated(self, project: Path, stub: StubRegistry) -> None:
        install_two_harnesses()
        edited = project / SKILL_CLAUDE
        edited.write_text("my own words\n")
        before = edited.read_bytes()
        stub.add(NAME, "1.1.0")
        code, out = aam("update")
        assert code != 0
        assert edited.read_bytes() == before
        assert "1.1.0" in (project / SKILL_CURSOR).read_text()
        rec = read_lock_file(project).packages[NAME]
        assert rec.harnesses["cursor"].version == "1.1.0"
        assert rec.harnesses["claude-code"].version == "1.0.0"
        assert SKILL_CLAUDE in out

    def test_missing_file_is_refused(self, project: Path, stub: StubRegistry) -> None:
        aam("install", NAME, "--platform", "claude")
        (project / SKILL_CLAUDE).unlink()
        stub.add(NAME, "1.1.0")
        code, _ = aam("update")
        assert code != 0
        assert not (project / SKILL_CLAUDE).exists()

    def test_dry_run_changes_nothing_and_json(self, project: Path, stub: StubRegistry) -> None:
        install_two_harnesses()
        (project / SKILL_CLAUDE).write_text("edit\n")
        stub.add(NAME, "1.1.0")
        lock_before = (project / ".aam" / "aam-lock.yaml").read_text()
        code, out = aam("update", "--dry-run", "--json")
        assert code == 0
        data = json.loads(out)
        pkg = data["packages"][0]
        assert pkg["target"] == "1.1.0" and pkg["status"] == "update"
        flags = {h["harness"]: [f for f in h["files"] if f["blocking"]] for h in pkg["harnesses"]}
        assert flags["claude-code"] and not flags["cursor"]
        assert (project / SKILL_CLAUDE).read_text() == "edit\n"
        assert (project / ".aam" / "aam-lock.yaml").read_text() == lock_before

    def test_skip_modified(self, project: Path, stub: StubRegistry) -> None:
        stub.add(NAME, "1.0.0", files={
            "skills/hello/SKILL.md": "v1 skill\n", "skills/hello/notes.md": "v1 notes\n"})
        aam("install", NAME, "--platform", "claude")
        (project / SKILL_CLAUDE).write_text("mine\n")
        stub.add(NAME, "1.1.0", files={
            "skills/hello/SKILL.md": "v2 skill\n", "skills/hello/notes.md": "v2 notes\n"})
        code, _ = aam("update", "--skip-modified")
        assert code == 0
        assert (project / SKILL_CLAUDE).read_text() == "mine\n"
        assert (project / ".claude/skills/hello/notes.md").read_text() == "v2 notes\n"
        # still flagged as locally modified afterwards
        code, out = aam("outdated", "--json")
        assert json.loads(out)["registry"][0]["has_local_modifications"] is True

    def test_force_saves_backup_then_overwrites(self, project: Path, stub: StubRegistry) -> None:
        aam("install", NAME, "--platform", "claude")
        (project / SKILL_CLAUDE).write_text("precious\n")
        stub.add(NAME, "1.1.0")
        code, out = aam("update", "--force")
        assert code == 0, out
        assert "1.1.0" in (project / SKILL_CLAUDE).read_text()
        saved = list((project / ".aam" / "backups").rglob("SKILL.md"))
        assert len(saved) == 1 and saved[0].read_text() == "precious\n"

    def test_platform_flag_limits_to_one_harness(self, project: Path, stub: StubRegistry) -> None:
        install_two_harnesses()
        stub.add(NAME, "1.1.0")
        assert aam("update", "--platform", "claude")[0] == 0
        rec = read_lock_file(project).packages[NAME]
        assert rec.harnesses["claude-code"].version == "1.1.0"
        assert rec.harnesses["cursor"].version == "1.0.0"
        assert "1.0.0" in (project / SKILL_CURSOR).read_text()

    def test_bad_download_checksum_changes_nothing(self, project: Path, stub: StubRegistry) -> None:
        install_two_harnesses()
        stub.add(NAME, "1.1.0")
        stub.tamper_body = True
        lock_before = (project / ".aam" / "aam-lock.yaml").read_text()
        code, _ = aam("update")
        assert code != 0
        assert "1.0.0" in (project / SKILL_CLAUDE).read_text()
        assert (project / ".aam" / "aam-lock.yaml").read_text() == lock_before
        assert not (project / ".aam" / "packages" / ".staging").exists()

    def test_failure_while_writing_rolls_back_all_pairs(
        self, project: Path, stub: StubRegistry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install_two_harnesses()
        stub.add(NAME, "1.1.0")
        import aam_cli.services.registry_update_service as svc

        real, calls = svc.apply_pair, {"n": 0}

        def flaky(*a: object, **k: object) -> object:
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk full")
            return real(*a, **k)  # type: ignore[arg-type]

        monkeypatch.setattr(svc, "apply_pair", flaky)
        lock_before = (project / ".aam" / "aam-lock.yaml").read_text()
        r = CliRunner().invoke(cli, ["update"])
        assert r.exit_code != 0
        assert "1.0.0" in (project / SKILL_CLAUDE).read_text()
        assert "1.0.0" in (project / SKILL_CURSOR).read_text()
        assert (project / ".aam" / "aam-lock.yaml").read_text() == lock_before

    def test_major_needs_flag_and_yanked_never_chosen(self, project: Path, stub: StubRegistry) -> None:
        aam("install", NAME, "--platform", "claude")
        stub.add(NAME, "2.0.0")
        code, out = aam("update", "--json")
        assert json.loads(out)["packages"][0]["status"] == "major"
        assert "1.0.0" in (project / SKILL_CLAUDE).read_text()
        stub.packages[NAME]["2.0.0"]["yanked"] = True
        stub.tags[NAME]["latest"] = "1.0.0"
        code, out = aam("update", "--allow-major", "--json")
        assert json.loads(out)["packages"][0]["status"] == "up_to_date"
        stub.add(NAME, "1.5.0", latest=False)
        stub.tags[NAME]["latest"] = "1.5.0"
        assert aam("update")[0] == 0
        assert "1.5.0" in (project / SKILL_CLAUDE).read_text()

    def test_to_exact_version_and_allow_major(self, project: Path, stub: StubRegistry) -> None:
        aam("install", NAME, "--platform", "claude")
        stub.add(NAME, "1.1.0")
        stub.add(NAME, "2.0.0", latest=False)
        assert aam("update", NAME, "--to", "2.0.0")[0] == 0  # reported as major, nothing changed
        assert "1.0.0" in (project / SKILL_CLAUDE).read_text()
        assert aam("update", NAME, "--to", "2.0.0", "--allow-major")[0] == 0
        assert "2.0.0" in (project / SKILL_CLAUDE).read_text()


class TestBaseline:
    def legacy(self, project: Path) -> None:
        """A record from an older AAM: no per-harness files."""
        aam("install", NAME, "--platform", "claude")
        lock = project / ".aam" / "aam-lock.yaml"
        data = yaml.safe_load(lock.read_text())
        del data["packages"][NAME]["harnesses"]
        lock.write_text(yaml.safe_dump(data))

    def test_unknown_baseline_is_refused_then_adopted(self, project: Path, stub: StubRegistry) -> None:
        self.legacy(project)
        stub.add(NAME, "1.1.0")
        before = (project / SKILL_CLAUDE).read_bytes()
        code, out = aam("update", "--platform", "claude")
        assert code != 0
        assert (project / SKILL_CLAUDE).read_bytes() == before
        assert aam("update", NAME, "--adopt", "--platform", "claude")[0] == 0
        assert (project / SKILL_CLAUDE).read_bytes() == before
        rec = read_lock_file(project).packages[NAME]
        assert SKILL_CLAUDE in rec.harnesses["claude-code"].files
        assert aam("update", "--platform", "claude")[0] == 0
        assert "1.1.0" in (project / SKILL_CLAUDE).read_text()

    def test_unknown_baseline_force_backs_up(self, project: Path, stub: StubRegistry) -> None:
        self.legacy(project)
        (project / SKILL_CLAUDE).write_text("mine\n")
        stub.add(NAME, "1.1.0")
        assert aam("update", "--force", "--platform", "claude")[0] == 0
        assert list((project / ".aam" / "backups").rglob("SKILL.md"))[0].read_text() == "mine\n"


class TestInstallForce:
    def test_install_force_lists_modified_and_refuses(self, project: Path, stub: StubRegistry) -> None:
        aam("install", NAME, "--platform", "claude")
        (project / SKILL_CLAUDE).write_text("mine\n")
        code, out = aam("install", NAME, "--platform", "claude", "--force")
        assert code != 0
        assert SKILL_CLAUDE in out
        assert (project / SKILL_CLAUDE).read_text() == "mine\n"

    def test_install_force_with_overwrite_modified_backs_up(self, project: Path) -> None:
        aam("install", NAME, "--platform", "claude")
        (project / SKILL_CLAUDE).write_text("mine\n")
        code, _ = aam("install", NAME, "--platform", "claude", "--force", "--overwrite-modified")
        assert code == 0
        assert "1.0.0" in (project / SKILL_CLAUDE).read_text()
        assert list((project / ".aam" / "backups").rglob("SKILL.md"))[0].read_text() == "mine\n"

    def test_install_force_on_clean_tree_reinstalls(self, project: Path) -> None:
        aam("install", NAME, "--platform", "claude")
        assert aam("install", NAME, "--platform", "claude", "--force")[0] == 0


class TestOutdatedUpgrade:
    def test_outdated_lists_registry_packages(self, project: Path, stub: StubRegistry) -> None:
        aam("install", NAME, "--platform", "claude")
        stub.add(NAME, "1.1.0")
        (project / SKILL_CLAUDE).write_text("x\n")
        code, out = aam("outdated", "--json")
        row = json.loads(out)["registry"][0]
        assert (row["name"], row["installed"], row["latest"]) == (NAME, "1.0.0", "1.1.0")
        assert row["outdated"] is True and row["has_local_modifications"] is True
        code, text = aam("outdated")
        assert NAME in text and "1.1.0" in text

    def test_upgrade_updates_registry_packages(self, project: Path, stub: StubRegistry) -> None:
        aam("install", NAME, "--platform", "claude")
        stub.add(NAME, "1.1.0")
        code, out = aam("upgrade")
        assert code == 0, out
        assert "1.1.0" in (project / SKILL_CLAUDE).read_text()

    def test_upgrade_refuses_modified(self, project: Path, stub: StubRegistry) -> None:
        aam("install", NAME, "--platform", "claude")
        (project / SKILL_CLAUDE).write_text("mine\n")
        stub.add(NAME, "1.1.0")
        code, _ = aam("upgrade")
        assert code != 0
        assert (project / SKILL_CLAUDE).read_text() == "mine\n"


class TestPartialUpdate:
    def test_skip_modified_keeps_old_version_so_force_still_works(
        self, project: Path, stub: StubRegistry
    ) -> None:
        aam("install", NAME, "--platform", "claude")
        (project / SKILL_CLAUDE).write_text("mine\n")
        stub.add(NAME, "1.1.0")
        assert aam("update", "--skip-modified")[0] == 0
        rec = read_lock_file(project).packages[NAME]
        assert rec.harnesses["claude-code"].version == "1.0.0"
        assert (project / SKILL_CLAUDE).read_text() == "mine\n"
        assert aam("update", "--force")[0] == 0
        assert "1.1.0" in (project / SKILL_CLAUDE).read_text()


def test_registry_error_is_a_clean_message(project: Path, stub: StubRegistry) -> None:
    stub.token = "needed"
    code, out = aam("search", "hello")
    assert code != 0
    assert "AAM_AUTH_REQUIRED" in out and "Traceback" not in out
