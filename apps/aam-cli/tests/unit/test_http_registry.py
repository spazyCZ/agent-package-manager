"""HttpRegistry against the in-memory contract stub (AC-1..AC-4, AC-6)."""

import json
import logging
from pathlib import Path

import httpx
import pytest
from jsonschema import ValidationError

from aam_cli.core.config import RegistrySource
from aam_cli.registry.errors import ChecksumMismatchError, PackageNotFoundError, RegistryError
from aam_cli.registry.factory import create_registry
from aam_cli.registry.http import HttpRegistry
from tests.registry_stub import StubRegistry, validate_contract

URL = "https://registry.example.com"
TOKEN = "aam_secret_token_value"


def client(stub: StubRegistry, token: str | None = None, **kw: str) -> HttpRegistry:
    return HttpRegistry("r", URL, token=token, transport=httpx.MockTransport(stub), **kw)


@pytest.fixture
def stub() -> StubRegistry:
    s = StubRegistry()
    s.add("@acme/hello", "1.0.0")
    s.add("@acme/hello", "1.1.0")
    s.add("@acme/hello", "2.0.0", yanked=True, latest=False)
    s.add("plain", "0.1.0")
    return s


class TestReads:
    def test_search(self, stub: StubRegistry) -> None:
        hits = client(stub).search("hello")
        assert [h.name for h in hits] == ["@acme/hello"]
        assert hits[0].latest == "1.1.0"
        assert hits[0].artifact_types == ["skill"]

    def test_search_without_query_lists_all(self, stub: StubRegistry) -> None:
        assert len(client(stub).search("")) == 2

    def test_versions_exclude_yanked_newest_first(self, stub: StubRegistry) -> None:
        assert client(stub).get_versions("@acme/hello") == ["1.1.0", "1.0.0"]

    def test_metadata_has_tags_and_yanked_flag(self, stub: StubRegistry) -> None:
        meta = client(stub).get_metadata("@acme/hello")
        assert meta.dist_tags == {"latest": "1.1.0"}
        assert {v.version: v.yanked for v in meta.versions}["2.0.0"] is True

    def test_unscoped_package(self, stub: StubRegistry) -> None:
        assert client(stub).get_versions("plain") == ["0.1.0"]

    def test_missing_package_is_keyerror_with_code(self, stub: StubRegistry) -> None:
        with pytest.raises(KeyError) as info:
            client(stub).get_versions("@acme/nope")
        assert isinstance(info.value, PackageNotFoundError)
        assert info.value.code == "AAM_PACKAGE_NOT_FOUND"

    def test_user_agent(self, stub: StubRegistry) -> None:
        from aam_cli import __version__

        client(stub).search("x")
        assert stub.requests[0].headers["user-agent"] == f"aam/{__version__}"


class TestErrors:
    def test_401_and_403_messages(self) -> None:
        stub = StubRegistry(token="right")
        with pytest.raises(RegistryError) as info:
            client(stub, token="wrong").search("x")
        assert info.value.code == "AAM_AUTH_REQUIRED"
        assert "token" in info.value.message

    def test_anonymous_works_without_organization(self, stub: StubRegistry) -> None:
        client(stub).search("x")
        req = stub.requests[0]
        assert "authorization" not in req.headers
        assert "x-registry-scope" not in req.headers

    def test_server_error_code_mapping(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429, json={"error": "rate_limited", "message": "slow down"},
                headers={"Retry-After": "3"},
            )

        reg = HttpRegistry("r", URL, transport=httpx.MockTransport(handler))
        with pytest.raises(RegistryError) as info:
            reg.search("x")
        assert info.value.code == "AAM_RATE_LIMITED"

    def test_unreachable(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("boom")

        reg = HttpRegistry("r", URL, transport=httpx.MockTransport(handler))
        with pytest.raises(RegistryError) as info:
            reg.search("x")
        assert info.value.code == "AAM_REGISTRY_UNREACHABLE"


class TestToken:
    def test_bearer_header_sent(self, stub: StubRegistry) -> None:
        client(stub, token=TOKEN).search("x")
        assert stub.requests[0].headers["authorization"] == f"Bearer {TOKEN}"

    def test_organization_header_is_configurable(self, stub: StubRegistry) -> None:
        client(stub, organization="acme-corp", organization_header="X-Org").search("x")
        assert stub.requests[0].headers["x-org"] == "acme-corp"

    def test_token_not_in_url_error_or_logs(self, caplog: pytest.LogCaptureFixture) -> None:
        stub = StubRegistry(token="other")
        caplog.set_level(logging.DEBUG)
        with pytest.raises(RegistryError) as info:
            client(stub, token=TOKEN).search("x")
        assert TOKEN not in str(info.value)
        assert TOKEN not in caplog.text
        assert all(TOKEN not in str(r.url) for r in stub.requests)

    def test_server_echo_of_token_is_redacted(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400, json={"error": "invalid_request", "message": f"bad {TOKEN}"}
            )

        reg = HttpRegistry("r", URL, token=TOKEN, transport=httpx.MockTransport(handler))
        with pytest.raises(RegistryError) as info:
            reg.search("x")
        assert TOKEN not in str(info.value)

    def test_refuses_token_over_plain_http(self, stub: StubRegistry) -> None:
        reg = HttpRegistry("r", "http://registry.example.com", token=TOKEN,
                           transport=httpx.MockTransport(stub))
        with pytest.raises(RegistryError) as info:
            reg.search("x")
        assert info.value.code == "AAM_INSECURE_TRANSPORT"
        assert stub.requests == []

    def test_plain_http_loopback_is_fine(self, stub: StubRegistry) -> None:
        reg = HttpRegistry("r", "http://127.0.0.1:8100", token=TOKEN,
                           transport=httpx.MockTransport(stub))
        reg.search("x")
        assert stub.requests[0].headers["authorization"] == f"Bearer {TOKEN}"

    def test_cross_host_redirect_drops_credentials(
        self, stub: StubRegistry, tmp_path: Path
    ) -> None:
        stub.redirect_download_to = "https://cdn.other.example/other/archive"
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return stub(request)

        reg = HttpRegistry("r", URL, token=TOKEN, organization="acme",
                           transport=httpx.MockTransport(handler))
        with pytest.raises(ChecksumMismatchError):
            reg.download("@acme/hello", "1.0.0", tmp_path)
        redirected = [r for r in seen if r.url.host == "cdn.other.example"]
        assert redirected
        assert "authorization" not in redirected[0].headers
        assert "x-registry-scope" not in redirected[0].headers

    def test_same_origin_redirect_keeps_token(self, stub: StubRegistry, tmp_path: Path) -> None:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/download") and calls["n"] == 0:
                calls["n"] += 1
                return httpx.Response(302, headers={"Location": request.url.path.replace("/download", "/download?x=1")})
            return stub(request)

        reg = HttpRegistry("r", URL, token=TOKEN, transport=httpx.MockTransport(handler))
        stub.token = TOKEN
        assert reg.download("plain", "0.1.0", tmp_path).is_file()


class TestDownload:
    def test_download_verifies_and_names_file(self, stub: StubRegistry, tmp_path: Path) -> None:
        path = client(stub).download("@acme/hello", "1.0.0", tmp_path)
        assert path.is_file()
        assert path.suffix == ".aam"
        assert path.read_bytes() == stub.packages["@acme/hello"]["1.0.0"]["data"]
        assert [p.name for p in tmp_path.iterdir()] == [path.name]

    @pytest.mark.parametrize("flag", ["tamper_header", "tamper_body", "omit_header"])
    def test_bad_checksum_fails_and_leaves_no_file(
        self, stub: StubRegistry, tmp_path: Path, flag: str
    ) -> None:
        setattr(stub, flag, True)
        with pytest.raises(ChecksumMismatchError) as info:
            client(stub).download("@acme/hello", "1.0.0", tmp_path)
        assert info.value.code == "AAM_CHECKSUM_MISMATCH"
        assert list(tmp_path.iterdir()) == []

    def test_header_and_metadata_disagree(self, stub: StubRegistry, tmp_path: Path) -> None:
        # Metadata promises other bytes than the server sends (and the header matches the body)
        stub.packages["@acme/hello"]["1.0.0"]["data"] = b"changed"
        real = stub._digest

        def digest(name: str, version: str) -> str:
            import hashlib

            return real(name, version) if version != "1.0.0" else hashlib.sha256(b"original").hexdigest()

        stub._digest = digest  # type: ignore[method-assign]

        def handler(request: httpx.Request) -> httpx.Response:
            resp = stub(request)
            if request.url.path.endswith("/download"):
                import hashlib

                resp.headers["X-Checksum-SHA256"] = hashlib.sha256(b"changed").hexdigest()
            return resp

        reg = HttpRegistry("r", URL, transport=httpx.MockTransport(handler))
        with pytest.raises(ChecksumMismatchError):
            reg.download("@acme/hello", "1.0.0", tmp_path)
        assert list(tmp_path.iterdir()) == []

    def test_version_checksum_format(self, stub: StubRegistry) -> None:
        value = client(stub).get_version_checksum("plain", "0.1.0")
        assert value.startswith("sha256:") and len(value) == 71


class TestFactory:
    def test_http_type_creates_client(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MY_TOKEN", "abc")
        src = RegistrySource(name="r", url=URL, type="http", token_env="MY_TOKEN",
                             organization="o")
        reg = create_registry(src)
        assert isinstance(reg, HttpRegistry)
        assert reg._token == "abc"
        assert reg._organization == "o"

    def test_old_config_entry_loads(self) -> None:
        src = RegistrySource(**json.loads('{"name":"x","url":"https://r.example","type":"http","default":false}'))
        assert src.token_env is None and src.organization is None


class TestContractDrift:
    def test_stub_bodies_validate_during_a_full_flow(self, stub: StubRegistry, tmp_path: Path) -> None:
        reg = client(stub)
        reg.search("hello")
        reg.get_metadata("@acme/hello")
        reg.list_versions("@acme/hello")
        reg.download("@acme/hello", "1.0.0", tmp_path)

    def test_drifted_body_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            validate_contract("SearchResult", {"packages": [{"name": "x"}], "total": 1, "page": 1, "pages": 1})

    def test_additional_property_is_drift(self) -> None:
        with pytest.raises(ValidationError):
            validate_contract("Checksum", {"sha256": "a" * 64, "md5": "b"})


class TestApiVersionHeader:
    """Later drafts of the contract send ``X-AAM-API-Version: 1.x``; any 1.* is compatible."""

    @staticmethod
    def call(value: str) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json={"packages": [], "total": 0, "page": 1, "pages": 0},
                headers={"X-AAM-API-Version": value},
            )

        HttpRegistry("r", URL, transport=httpx.MockTransport(handler)).search("x")

    @pytest.mark.parametrize("value", ["1", "1.0", "1.2.3"])
    def test_major_one_is_accepted(self, value: str) -> None:
        self.call(value)

    @pytest.mark.parametrize("value", ["2", "0.9", "11", "1x", "1.", "1.x", ""])
    def test_other_versions_are_refused(self, value: str) -> None:
        with pytest.raises(RegistryError) as info:
            self.call(value)
        assert info.value.code == "AAM_REGISTRY_INCOMPATIBLE"
