"""The client against the pinned registry OpenAPI: operations, statuses, headers, schemas (AC-6)."""

import hashlib
import json
from pathlib import Path

import httpx
import pytest
import yaml

from aam_cli.core.platforms import PLATFORM_ALIASES, PLATFORMS
from aam_cli.registry.errors import RegistryError
from aam_cli.registry.http import HttpRegistry
from tests.contract_check import CONTRACT_DIR, Contract, ContractTransport
from tests.registry_stub import StubRegistry

URL = "https://registry.example.com"
HASHES = {
    "openapi.yaml": "ffb25d16b3ac94eb43f11bbceb908d1b84ca4a9997c0636730a7d1586901c21f",
    "common.yaml": "511d032c571c5acfff5c8239aff9d95d679b867acd961be354b410d4414b279c",
    "schemas.yaml": "47918b90f26ad517b5a032b3104beef0e2a2ceb4e19d8239e5e2add88889a1ec",
}


def make(stub: StubRegistry, contract: Contract | None = None, token: str | None = None) -> tuple[HttpRegistry, ContractTransport]:
    transport = ContractTransport(httpx.MockTransport(stub), contract)
    return HttpRegistry("r", URL, token=token, transport=transport), transport


@pytest.fixture
def stub() -> StubRegistry:
    s = StubRegistry()
    s.add("@acme/hello", "1.0.0")
    s.add("@acme/hello", "1.1.0")
    s.add("@acme/hello", "2.0.0", yanked=True, latest=False)
    s.add("plain", "0.1.0")
    return s


def test_pinned_files_match_their_recorded_hashes() -> None:
    for name, digest in HASHES.items():
        assert hashlib.sha256((CONTRACT_DIR / name).read_bytes()).hexdigest() == digest, name
    source = (CONTRACT_DIR / "SOURCE.md").read_text()
    assert all(d in source for d in HASHES.values())


def test_contract_has_the_operations_the_client_uses() -> None:
    ids = {op["id"] for op in Contract().operations}
    assert {"searchPackages", "getPackage", "getScopedPackage", "listVersions", "listScopedVersions",
            "getVersion", "getScopedVersion", "downloadVersion", "downloadScopedVersion",
            "listTags", "listScopedTags"} <= ids


def test_path_matching_uses_parameter_schemas() -> None:
    c = Contract()
    assert c.match("GET", "/api/v1/packages/@acme/hello")[0]["id"] == "getScopedPackage"  # type: ignore[index]
    assert c.match("GET", "/api/v1/packages/plain/1.0.0")[0]["id"] == "getVersion"  # type: ignore[index]
    assert c.match("GET", "/api/v1/packages/@acme/hello/1.0.0/download")[0]["id"] == "downloadScopedVersion"  # type: ignore[index]
    assert c.match("GET", "/api/v1/nothing") is None


class TestClientTraffic:
    def test_every_exchange_of_the_normal_flows_conforms(self, stub: StubRegistry, tmp_path: Path) -> None:
        reg, t = make(stub)
        reg.search("hello")
        reg.search("")
        reg.get_metadata("@acme/hello")
        reg.get_metadata("plain")
        reg.get_versions("@acme/hello")
        reg.list_versions("plain")
        reg.get_version_info("@acme/hello", "1.0.0")
        reg.get_version_checksum("plain", "0.1.0")
        reg.download("@acme/hello", "1.1.0", tmp_path)
        reg.download("plain", "0.1.0", tmp_path)
        assert t.violations == []
        assert {"searchPackages", "getScopedPackage", "getPackage", "listScopedTags", "listTags",
                "listScopedVersions", "listVersions", "getScopedVersion", "getVersion",
                "downloadScopedVersion", "downloadVersion"} <= t.operations_seen

    def test_error_responses_conform(self, stub: StubRegistry) -> None:
        reg, t = make(stub)
        for call in (lambda: reg.get_versions("@acme/nope"),
                     lambda: reg.get_version_info("@acme/hello", "9.9.9")):
            with pytest.raises(RegistryError):
                call()
        stub.token = "needed"
        reg2, t2 = make(stub, token="wrong")
        with pytest.raises(RegistryError):
            reg2.search("x")
        assert t.violations == [] and t2.violations == []


class TestDriftIsDetected:
    def test_a_server_that_drops_a_required_header(self, stub: StubRegistry, tmp_path: Path) -> None:
        stub.omit_header = True
        reg, t = make(stub)
        with pytest.raises(RegistryError):
            reg.download("plain", "0.1.0", tmp_path)
        assert any("X-Checksum-SHA256" in v or "x-checksum-sha256" in v.lower() for v in t.violations)

    def test_an_extra_property_in_a_body(self, stub: StubRegistry) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            r = stub(request)
            if request.url.path == "/api/v1/packages":
                body = r.json()
                body["surprise"] = True
                return httpx.Response(200, json=body, headers=r.headers)
            return r

        t = ContractTransport(httpx.MockTransport(handler))
        HttpRegistry("r", URL, transport=t).search("x")
        assert any("surprise" in v or "Additional properties" in v for v in t.violations)

    def test_an_undeclared_status(self, stub: StubRegistry) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(202, json={}, headers={"X-AAM-API-Version": "1"})

        t = ContractTransport(httpx.MockTransport(handler))
        HttpRegistry("r", URL, transport=t).search("x")
        assert any("status 202" in v for v in t.violations)

    def test_a_contract_change_is_noticed(self, stub: StubRegistry) -> None:
        # The contract now demands a different checksum pattern: the unchanged stub no longer conforms.
        files = {p.name: yaml.safe_load(p.read_text()) for p in CONTRACT_DIR.glob("*.yaml")}
        files["schemas.yaml"]["Checksum"]["properties"]["sha256"]["pattern"] = "^[A-F0-9]{64}$"
        reg, t = make(stub, Contract(overrides=files))
        reg.get_version_info("plain", "0.1.0")
        assert any("does not match" in v for v in t.violations)

    def test_a_removed_operation_is_noticed(self, stub: StubRegistry) -> None:
        files = {p.name: yaml.safe_load(p.read_text()) for p in CONTRACT_DIR.glob("*.yaml")}
        del files["openapi.yaml"]["paths"]["/api/v1/packages/@{scope}/{name}/tags"]
        reg, t = make(stub, Contract(overrides=files))
        reg.get_metadata("@acme/hello")
        assert any("no such operation" in v for v in t.violations)

    def test_a_client_request_outside_the_contract_is_noticed(self, stub: StubRegistry) -> None:
        reg, t = make(stub)
        reg._get_json("/api/v1/packages", {"bogus": "1"})
        assert any("bogus" in v for v in t.violations)


class TestHarnessFixture:
    def test_fixture_matches_the_client_and_any_contract_enum(self) -> None:
        fixture = json.loads((Path(__file__).parents[1] / "contract" / "harness-names.json").read_text())
        assert fixture["canonical"] == list(PLATFORMS)
        assert fixture["aliases"] == PLATFORM_ALIASES
        schemas = yaml.safe_load((CONTRACT_DIR / "schemas.yaml").read_text())
        if "Harness" in schemas:  # the pinned draft has none yet; a later revision must agree
            assert schemas["Harness"]["enum"] == fixture["canonical"]


class TestHeaderValuesAndMediaTypes:
    def test_a_changed_header_value_is_noticed(self, stub: StubRegistry) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            r = stub(request)
            r.headers["Cache-Control"] = "max-age=60"
            return r

        t = ContractTransport(httpx.MockTransport(handler))
        HttpRegistry("r", URL, transport=t).search("x")
        assert any("Cache-Control" in v and "no-store" in v for v in t.violations)

    def test_a_changed_header_schema_in_the_contract_is_noticed(self, stub: StubRegistry) -> None:
        files = {p.name: yaml.safe_load(p.read_text()) for p in CONTRACT_DIR.glob("*.yaml")}
        files["common.yaml"]["headers"]["CacheControl"]["schema"]["const"] = "private"
        reg, t = make(stub, Contract(overrides=files))
        reg.search("x")
        assert any("Cache-Control" in v for v in t.violations)

    def test_an_api_version_value_outside_the_schema_is_noticed(self, stub: StubRegistry) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            r = stub(request)
            r.headers["X-AAM-API-Version"] = "2"
            return r

        t = ContractTransport(httpx.MockTransport(handler))
        with pytest.raises(RegistryError):
            HttpRegistry("r", URL, transport=t).search("x")
        assert any("X-AAM-API-Version" in v for v in t.violations)

    def test_a_wrong_media_type_for_a_json_body_is_noticed(self, stub: StubRegistry) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            r = stub(request)
            r.headers["Content-Type"] = "text/plain"
            return r

        t = ContractTransport(httpx.MockTransport(handler))
        HttpRegistry("r", URL, transport=t).search("x")
        assert any("media type" in v or "content type" in v for v in t.violations)

    def test_a_required_query_parameter_that_the_client_omits_is_noticed(self, stub: StubRegistry) -> None:
        files = {p.name: yaml.safe_load(p.read_text()) for p in CONTRACT_DIR.glob("*.yaml")}
        files["common.yaml"]["parameters"]["Query"]["required"] = True
        reg, t = make(stub, Contract(overrides=files))
        reg.search("")
        assert any("required query parameter" in v and "q" in v for v in t.violations)

    def test_the_provenance_limit_is_stated(self) -> None:
        text = (CONTRACT_DIR / "SOURCE.md").read_text()
        assert "not verified" in text and "copy integrity" in text
