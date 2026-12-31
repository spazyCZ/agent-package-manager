"""Whole workflow against HTTP registries: source choice, dependencies, manifests, publish."""

import hashlib
import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner, Result

from aam_cli.core.config import (
    AamConfig,
    RegistrySource,
    canonical_registry_url,
    load_config,
    save_global_config,
)
from aam_cli.core.manifest import load_manifest
from aam_cli.core.version import find_best_match
from aam_cli.core.workspace import LockedPackage, read_lock_file, write_lock_file
from aam_cli.main import cli
from aam_cli.registry.http import HttpRegistry
from aam_cli.registry.local import LocalRegistry
from aam_cli.services.registry_update_service import run_update
from aam_cli.utils.archive import create_archive
from tests.registry_stub import StubRegistry

Run = Callable[..., Result]
SKILL = {"skills/tool/SKILL.md": "# tool\n"}


@pytest.fixture
def corp() -> StubRegistry:
    return StubRegistry(token="tok-corp")


@pytest.fixture
def public() -> StubRegistry:
    return StubRegistry()


@pytest.fixture
def project(
    corp: StubRegistry, public: StubRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """An empty project; ``corp`` is the default registry, ``public`` a second one."""
    stubs = {"corp.example.com": corp, "public.example.com": public}
    transport = httpx.MockTransport(lambda request: stubs[request.url.host](request))
    real_init = HttpRegistry.__init__

    def init(self: HttpRegistry, *args: object, **kwargs: object) -> None:
        kwargs["transport"] = transport
        real_init(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(HttpRegistry, "__init__", init)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("CORP_TOKEN", "tok-corp")
    save_global_config(AamConfig(default_platform="claude-code", registries=[
        RegistrySource(
            name="corp", url="https://corp.example.com", type="http", default=True,
            token_env="CORP_TOKEN",
        ),
        RegistrySource(name="public", url="https://public.example.com", type="http"),
    ]))
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def aam(project: Path) -> Run:
    def run(*args: str, ok: bool = True) -> Result:
        result = CliRunner().invoke(cli, list(args))
        assert (result.exit_code == 0) is ok, result.output
        assert result.exception is None or isinstance(result.exception, SystemExit)
        return result

    return run


def flat(result: Result) -> str:
    return " ".join(result.output.split())


def packages(project: Path) -> dict[str, tuple[str, str]]:
    return {n: (p.version, p.source) for n, p in read_lock_file(project).packages.items()}


# -- one source per package -------------------------------------------------


def test_missing_package_is_not_taken_from_another_registry(
    aam: Run, public: StubRegistry, project: Path
) -> None:
    public.add("@acme/tool", "9.0.0")
    result = aam("install", "@acme/tool", ok=False)
    assert "not found in registry 'corp'" in flat(result)
    assert public.requests == [] and packages(project) == {}


def test_missing_version_is_not_taken_from_another_registry(
    aam: Run, corp: StubRegistry, public: StubRegistry, project: Path
) -> None:
    corp.add("@acme/tool", "1.0.0")
    public.add("@acme/tool", "2.0.0")
    assert "Available: 1.0.0" in flat(aam("install", "@acme/tool@2.0.0", ok=False))
    assert public.requests == [] and packages(project) == {}


def test_explicit_registry_and_scope_mapping(
    aam: Run, public: StubRegistry, project: Path
) -> None:
    public.add("@pub/one", "1.0.0")
    public.add("@pub/two", "1.0.0")
    aam("install", "@pub/one", "--registry", "public")
    aam("registry", "remove", "public")
    aam("registry", "add", "public", "https://public.example.com", "--scope", "@pub")
    aam("install", "@pub/two")
    assert packages(project) == {
        "@pub/one": ("1.0.0", "public"), "@pub/two": ("1.0.0", "public"),
    }


def test_scope_can_be_mapped_only_once(aam: Run) -> None:
    aam("registry", "add", "a", "https://a.example.com", "--scope", "@x")
    result = aam("registry", "add", "b", "https://b.example.com", "--scope", "x", ok=False)
    assert "mapped to both" in flat(result)
    assert load_config().get_registry_by_name("b") is None


def test_unknown_registry(aam: Run) -> None:
    assert "not configured" in flat(aam("install", "@a/b", "--registry", "nope", ok=False))


# -- dependencies -------------------------------------------------------------


def test_dependencies_are_installed_transitively(
    aam: Run, corp: StubRegistry, project: Path
) -> None:
    corp.add("@acme/app", "1.0.0", dependencies={"@acme/lib": "^1.0"})
    corp.add("@acme/lib", "1.4.0", dependencies={"@acme/base": ">=1.0.0 <2.0.0"})
    corp.add("@acme/lib", "2.0.0")
    corp.add("@acme/base", "1.1.0")
    aam("install", "@acme/app")
    assert {n: v for n, (v, _) in packages(project).items()} == {
        "@acme/app": "1.0.0", "@acme/lib": "1.4.0", "@acme/base": "1.1.0",
    }
    assert (project / ".claude/skills/lib/SKILL.md").is_file()


def test_missing_dependency_installs_nothing(
    aam: Run, corp: StubRegistry, public: StubRegistry, project: Path
) -> None:
    corp.add("@acme/app", "1.0.0", dependencies={"lib": "*"})
    public.add("lib", "1.0.0")
    result = aam("install", "@acme/app", ok=False)
    assert "'lib' (needed by @acme/app)" in flat(result)
    assert "Searching sources" not in result.output
    assert packages(project) == {} and not (project / ".claude").exists()


def test_fitting_installed_dependency_is_kept(
    aam: Run, corp: StubRegistry, project: Path
) -> None:
    corp.add("@acme/lib", "1.0.0")
    aam("install", "@acme/lib")
    skill = project / ".claude/skills/lib/SKILL.md"
    skill.write_text("edited\n")
    corp.add("@acme/lib", "1.5.0")
    corp.add("@acme/app", "1.0.0", dependencies={"@acme/lib": "^1.0.0"})
    aam("install", "@acme/app", "--force")
    assert packages(project)["@acme/lib"][0] == "1.0.0"
    assert skill.read_text() == "edited\n"


def test_conflict_with_an_installed_package(
    aam: Run, corp: StubRegistry, project: Path
) -> None:
    corp.add("@acme/lib", "1.0.0")
    corp.add("@acme/lib", "2.0.0")
    corp.add("@acme/old", "1.0.0", dependencies={"@acme/lib": "^1.0.0"})
    corp.add("@acme/new", "1.0.0", dependencies={"@acme/lib": "^2.0.0"})
    aam("install", "@acme/old")
    before = packages(project)
    assert "@acme/old needs" in flat(aam("install", "@acme/new", ok=False))
    assert packages(project) == before


def test_dependency_installed_from_another_source_is_refused(
    aam: Run, corp: StubRegistry, public: StubRegistry, project: Path
) -> None:
    public.add("lib", "1.0.0")
    corp.add("lib", "1.0.0")
    corp.add("app", "1.0.0", dependencies={"lib": "*"})
    aam("install", "lib", "--registry", "public")
    assert "installed from 'public (https://public.example.com)'" in flat(aam("install", "app", ok=False))
    assert packages(project) == {"lib": ("1.0.0", "public")}


def test_dependency_cycle(aam: Run, corp: StubRegistry, project: Path) -> None:
    corp.add("a", "1.0.0", dependencies={"b": "*"})
    corp.add("b", "1.0.0", dependencies={"a": "*"})
    aam("install", "a")
    assert set(packages(project)) == {"a", "b"}


def test_explicit_dependency_registry_is_enforced(
    aam: Run, corp: StubRegistry, public: StubRegistry, project: Path
) -> None:
    # The metadata has no room for the registry, so only the archive says "public".
    corp.add(
        "app", "1.0.0", files=SKILL, listed_dependencies={"lib": "*"},
        agent_json={"dependencies": {"lib": {"version": "*", "registry": "public"}}},
    )
    corp.add("lib", "1.0.0")
    public.add("lib", "1.0.0")
    assert "from registry 'public'" in flat(aam("install", "app", ok=False))
    assert packages(project) == {}
    aam("install", "lib", "--registry", "public")
    assert "installed from 'public (https://public.example.com)'" in flat(aam("install", "app", ok=False))


def test_local_registry_resolves_dependencies_with_explicit_registry(
    aam: Run, public: StubRegistry, project: Path, tmp_path: Path
) -> None:
    public.add("lib", "1.2.0")
    LocalRegistry.init_registry(tmp_path / "reg")
    aam("registry", "add", "files", f"file://{tmp_path / 'reg'}")
    package = write_package(tmp_path / "app", name="app", dependencies={
        "lib": {"version": "^1", "registry": "https://public.example.com/"},
    })
    LocalRegistry("files", tmp_path / "reg").publish(create_archive(package, tmp_path / "app.aam"))
    aam("install", "app", "--registry", "files")
    assert packages(project) == {"app": ("1.0.0", "files"), "lib": ("1.2.0", "public")}


# -- update ---------------------------------------------------------------------


def test_update_installs_new_dependencies(
    aam: Run, corp: StubRegistry, project: Path
) -> None:
    corp.add("app", "1.0.0")
    aam("install", "app")
    corp.add("app", "1.1.0", dependencies={"lib": "^1.0.0"})
    corp.add("lib", "1.0.0")
    assert "lib@1.0.0" in flat(aam("update", "--dry-run"))
    assert set(packages(project)) == {"app"}
    aam("update")
    assert packages(project) == {"app": ("1.1.0", "corp"), "lib": ("1.0.0", "corp")}
    assert read_lock_file(project).packages["app"].dependencies == {"lib": "^1.0.0"}
    assert not (project / ".aam/packages/.staging").exists()


def test_refused_update_does_not_install_dependencies(
    aam: Run, corp: StubRegistry, project: Path
) -> None:
    corp.add("app", "1.0.0")
    aam("install", "app")
    (project / ".claude/skills/app/SKILL.md").write_text("mine\n")
    corp.add("app", "1.1.0", dependencies={"lib": "^1.0.0"})
    corp.add("lib", "1.0.0")
    aam("update", ok=False)
    assert packages(project) == {"app": ("1.0.0", "corp")}


def test_update_moves_a_dependency_that_is_also_listed_later(
    aam: Run, corp: StubRegistry, project: Path
) -> None:
    corp.add("app", "1.0.0", dependencies={"lib": "^1.0.0"})
    corp.add("lib", "1.0.0")
    aam("install", "app")
    corp.add("app", "1.1.0", dependencies={"lib": "^1.5.0"})
    corp.add("lib", "1.6.0")
    aam("update")
    assert {n: v for n, (v, _) in packages(project).items()} == {"app": "1.1.0", "lib": "1.6.0"}


def test_update_is_held_by_a_dependent(aam: Run, corp: StubRegistry, project: Path) -> None:
    corp.add("app", "1.0.0", dependencies={"lib": "~1.0.0"})
    corp.add("lib", "1.0.0")
    aam("install", "app")
    corp.add("lib", "1.1.0")
    [report] = run_update(project, load_config(project), ["lib"])
    assert report.status == "held" and "app needs" in report.reason
    assert packages(project)["lib"][0] == "1.0.0"


# -- registry URL in the lock file -----------------------------------------------


def point(name: str, url: str) -> None:
    """Make the configured registry *name* lead to *url*."""
    config = load_config()
    source = config.get_registry_by_name(name)
    assert source is not None
    source.url = url
    save_global_config(config)


def test_lock_records_the_registry_url(aam: Run, corp: StubRegistry, project: Path) -> None:
    corp.add("app", "1.0.0", dependencies={"lib": "*"})
    corp.add("lib", "1.0.0")
    aam("install", "app")
    lock = read_lock_file(project)
    assert {p.registry_url for p in lock.packages.values()} == {"https://corp.example.com"}
    assert "https://corp.example.com" in aam("info", "app").output


def test_same_registry_name_with_another_url_is_another_source(
    aam: Run, corp: StubRegistry, public: StubRegistry, project: Path
) -> None:
    corp.add("lib", "1.0.0")
    aam("install", "lib")
    aam("registry", "remove", "public")
    point("corp", "https://public.example.com")
    public.add("lib", "1.5.0")
    public.add("app", "1.0.0", dependencies={"lib": "*"})
    assert "installed from 'corp (https://corp.example.com)'" in flat(aam("install", "app", ok=False))
    assert "https://corp.example.com, which is not configured" in flat(aam("update"))
    assert "corp.example.com" in json.dumps(json.loads(aam("outdated", "--json").output))
    assert packages(project) == {"lib": ("1.0.0", "corp")}


def test_same_url_under_another_name_is_the_same_source(
    aam: Run, corp: StubRegistry, project: Path
) -> None:
    corp.add("lib", "1.0.0")
    aam("install", "lib")
    config = load_config()
    config.registries[0].name = "renamed"
    save_global_config(config)
    corp.add("lib", "1.1.0")
    corp.add("app", "1.0.0", dependencies={"lib": "^1.0.0"})
    aam("install", "app")
    assert packages(project)["lib"] == ("1.0.0", "corp")
    aam("update")
    assert packages(project)["lib"] == ("1.1.0", "renamed")


def test_lock_without_url_still_works_and_update_adds_it(
    aam: Run, corp: StubRegistry, project: Path
) -> None:
    corp.add("lib", "1.0.0")
    aam("install", "lib")
    path = project / ".aam/aam-lock.yaml"
    old = [line for line in path.read_text().splitlines() if "registry_url" not in line]
    path.write_text("\n".join(old) + "\n")
    assert read_lock_file(project).packages["lib"].registry_url is None
    corp.add("lib", "1.1.0")
    aam("update")
    record = read_lock_file(project).packages["lib"]
    assert (record.version, record.registry_url) == ("1.1.0", "https://corp.example.com")


def test_file_registry_may_live_elsewhere_on_another_machine() -> None:
    config = AamConfig(registries=[RegistrySource(name="files", url="file:///mnt/b", type="local")])
    found = config.get_locked_registry("files", "file:///mnt/a")
    assert found is not None and found.name == "files"


@pytest.mark.parametrize(("url", "canonical"), [
    ("https://User:secret@Registry.Example.com:443/?token=x#y", "https://registry.example.com"),
    ("http://127.0.0.1:8100/base/", "http://127.0.0.1:8100/base"),
    ("file:///home/me/Reg", "file:///home/me/Reg"),
])
def test_recorded_url_has_no_credentials(url: str, canonical: str) -> None:
    assert canonical_registry_url(url) == canonical


# -- package.agent.json -----------------------------------------------------------


def write_package(root: Path, **manifest: object) -> Path:
    (root / "skills/tool").mkdir(parents=True)
    (root / "skills/tool/SKILL.md").write_text("# tool\n")
    (root / "package.agent.json").write_text(
        json.dumps({"name": "@acme/tool", "version": "1.0.0", **manifest})
    )
    return root


def test_install_package_agent_json(aam: Run, corp: StubRegistry, project: Path) -> None:
    corp.add(
        "@acme/tool", "1.0.0", files={**SKILL, "skills/tool/extra.md": "more\n"},
        agent_json={"author": {"name": "Acme"}, "x-unknown": {}, "artifacts": {
            "skills": [{"name": "tool", "path": "skills/tool/SKILL.md", "description": "T"}],
        }},
    )
    aam("install", "@acme/tool")
    assert (project / ".claude/skills/tool/extra.md").is_file()
    aam("list")
    aam("uninstall", "@acme/tool")
    assert packages(project) == {}


def test_agent_json_is_discovered_and_wins_over_aam_yaml(tmp_path: Path) -> None:
    root = write_package(tmp_path / "p")
    (root / "agents/helper").mkdir(parents=True)
    (root / "agents/helper/agent.yaml").write_text("name: helper\n")
    (root / "aam.yaml").write_text("name: other\n")
    manifest = load_manifest(root)
    assert manifest.name == "@acme/tool"
    assert [(t, a.path) for t, a in manifest.all_artifacts] == [
        ("agent", "agents/helper/"), ("skill", "skills/tool/"),
    ]


@pytest.mark.parametrize("bad", [
    {"skills": "../outside"}, {"dependencies": {"x": {"version": "1.0.0"}}},
    {"dependencies": {"x": 1}}, {"artifacts": {"skills": [{"name": "t", "path": "../t"}]}},
    {"componentRequirements": {"mcp": "maybe"}}, {"version": None},
])
def test_invalid_agent_json(tmp_path: Path, bad: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        load_manifest(write_package(tmp_path / "p", **bad))


def test_required_hooks_stop_the_install(aam: Run, corp: StubRegistry, project: Path) -> None:
    files = {**SKILL, "hooks/hooks.json": "{}"}
    corp.add("tool", "1.0.0", files=files, agent_json={})
    assert "requires hooks" in flat(aam("install", "tool", ok=False))
    assert packages(project) == {} and not (project / ".claude").exists()
    corp.add("tool", "1.0.1", files=files, agent_json={"componentRequirements": {"hooks": "optional"}})
    aam("install", "tool")


def test_required_hooks_stop_a_directory_install(aam: Run, project: Path, tmp_path: Path) -> None:
    root = write_package(tmp_path / "p", hooks={"PreToolUse": []})
    assert "requires hooks" in flat(aam("install", str(root), ok=False))
    assert packages(project) == {}


# -- pack and publish ---------------------------------------------------------------


@pytest.fixture
def package(project: Path) -> Path:
    write_package(project, description="A tool")
    return project


def test_pack_publish_install(
    aam: Run, corp: StubRegistry, package: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = (package / "package.agent.json").read_bytes()
    aam("pkg", "validate")
    aam("pkg", "pack")
    assert (package / "package.agent.json").read_bytes() == manifest
    out = flat(aam("pkg", "publish"))
    assert "Published @acme/tool@1.0.0" in out and "not visible" not in out
    sent = (package / "acme-tool-1.0.0.aam").read_bytes()
    assert corp.packages["@acme/tool"]["1.0.0"]["data"] == sent
    assert "already exists" in flat(aam("pkg", "publish", ok=False))

    consumer = tmp_path / "consumer"
    consumer.mkdir()
    monkeypatch.chdir(consumer)
    aam("install", "@acme/tool")
    assert packages(consumer) == {"@acme/tool": ("1.0.0", "corp")}


def test_publish_reports_a_version_under_review(
    aam: Run, corp: StubRegistry, package: Path
) -> None:
    corp.review_first = True
    aam("pkg", "pack")
    assert "not visible in the registry yet" in flat(aam("pkg", "publish"))


@pytest.mark.parametrize(("status", "error", "text"), [
    (401, "unauthorized", "requires a valid token"),
    (403, "forbidden", "not allowed to do this"),
    (413, "archive_too_large", "AAM_ARCHIVE_TOO_LARGE"),
])
def test_publish_refused(
    aam: Run, corp: StubRegistry, package: Path, status: int, error: str, text: str
) -> None:
    corp.publish_error = (status, error)
    aam("pkg", "pack")
    out = aam("pkg", "publish", ok=False)
    assert text in flat(out) and "tok-corp" not in out.output


def test_publish_needs_a_token(aam: Run, public: StubRegistry, package: Path) -> None:
    aam("pkg", "pack")
    out = aam("pkg", "publish", "--registry", "public", ok=False)
    assert "requires a token" in flat(out) and public.requests == []


def test_publish_rejects_a_wrong_confirmation(
    aam: Run, corp: StubRegistry, package: Path
) -> None:
    corp.publish_checksum = "0" * 64
    aam("pkg", "pack")
    assert "another checksum" in flat(aam("pkg", "publish", ok=False))


def test_publish_dry_run_and_tag(aam: Run, corp: StubRegistry, package: Path) -> None:
    aam("pkg", "pack")
    aam("pkg", "publish", "--dry-run")
    assert "only the 'latest' tag" in flat(aam("pkg", "publish", "--tag", "beta", ok=False))
    assert corp.requests == []


def test_publish_never_picks_another_version(
    aam: Run, corp: StubRegistry, package: Path
) -> None:
    aam("pkg", "pack")
    path = package / "package.agent.json"
    path.write_text(path.read_text().replace("1.0.0", "1.1.0"))
    assert "acme-tool-1.0.0.aam" in flat(aam("pkg", "publish", ok=False))
    (package / "acme-tool-1.0.0.aam").rename(package / "acme-tool-1.1.0.aam")
    assert "contains @acme/tool@1.0.0" in flat(aam("pkg", "publish", ok=False))
    assert corp.requests == []


def test_publish_upload_is_not_redirected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(307, headers={"Location": "https://evil.example.com/"})

    archive = tmp_path / "x.aam"
    archive.write_bytes(b"x")
    registry = HttpRegistry(
        "r", "https://corp.example.com", token="t0ken-value", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(Exception, match="AAM_UNSAFE_REDIRECT"):
        registry.publish(archive)
    assert seen == ["corp.example.com"]


def test_archive_is_reproducible_and_honours_files(tmp_path: Path) -> None:
    import tarfile

    digests = set()
    for i in range(2):
        root = write_package(tmp_path / str(i), files=["skills/**"])
        (root / "private-notes.md").write_text("no\n")
        (root / "README.md").write_text("yes\n")
        (root / "old-0.1.0.aam").write_bytes(b"old")
        archive = create_archive(root, tmp_path / f"{i}.aam")
        digests.add(hashlib.sha256(archive.read_bytes()).hexdigest())
        with tarfile.open(archive) as tar:
            assert tar.getnames() == ["README.md", "package.agent.json", "skills/tool/SKILL.md"]
    assert len(digests) == 1


def test_files_must_not_leave_out_an_artifact(tmp_path: Path) -> None:
    root = write_package(tmp_path / "p", files=["README.md"])
    with pytest.raises(ValueError, match="belongs to artifact 'tool'"):
        create_archive(root, tmp_path / "p.aam")


# -- versions ------------------------------------------------------------------------


@pytest.mark.parametrize(("constraint", "best"), [
    ("^1.3", "1.10.0"), ("^1", "1.10.0"), ("~1.2", "1.2.9"), ("~1", "1.10.0"),
    (">=1.2.0 <1.10.0", "1.2.9"), (">= 1.2.0, < 1.10.0", "1.2.9"), ("*", "2.0.0"),
    ("^0.2", "0.2.5"), ("^0", "0.3.0"), ("3.0.0-beta.1", "3.0.0-beta.1"), (">=3.0.0-alpha.1", "3.0.0-beta.1"),
])
def test_version_ranges(constraint: str, best: str) -> None:
    versions = ["0.2.5", "0.3.0", "1.2.9", "1.10.0", "2.0.0", "3.0.0-beta.1"]
    assert find_best_match(constraint, versions) == best


def test_local_directory_install_satisfies_a_dependency(
    aam: Run, corp: StubRegistry, project: Path
) -> None:
    lock = read_lock_file(project)
    lock.packages["lib"] = LockedPackage(version="1.0.0", source="local", checksum="")
    (project / ".aam").mkdir(exist_ok=True)
    write_lock_file(lock, project)
    corp.add("app", "1.0.0", dependencies={"lib": "^1.0.0"})
    corp.add("app2", "1.0.0", dependencies={"lib": "^2.0.0"})
    aam("install", "app")
    assert packages(project)["lib"] == ("1.0.0", "local")
    assert "local directory" in flat(aam("install", "app2", ok=False))
