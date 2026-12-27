"""Server echoes, hostile redirects and library debug logging never expose the token."""

import logging
from pathlib import Path

import httpx
import pytest

from aam_cli.registry.errors import RegistryError
from aam_cli.registry.http import HttpRegistry
from aam_cli.utils.redaction import install_log_redaction, redact, register_secret
from tests.registry_stub import StubRegistry

URL = "https://registry.example.com"
TOKEN = "SYNTHETIC-TOKEN-9f8e7d6c5b4a"


def reg(handler: httpx.MockTransport | StubRegistry, **kw: object) -> HttpRegistry:
    transport = handler if isinstance(handler, httpx.MockTransport) else httpx.MockTransport(handler)
    return HttpRegistry("r", URL, token=TOKEN, transport=transport, **kw)  # type: ignore[arg-type]


class TestHeaderEcho:
    def test_token_echoed_in_api_version_header_is_not_printed(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"error": "invalid_request", "message": "bad"},
                                  headers={"X-AAM-API-Version": f"Bearer {TOKEN}"})

        with pytest.raises(RegistryError) as info:
            reg(httpx.MockTransport(handler)).search("x")
        assert TOKEN not in str(info.value)
        assert info.value.code == "AAM_REGISTRY_INCOMPATIBLE"

    def test_any_header_value_in_the_message_is_sanitized(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={}, headers={"X-AAM-API-Version": "2\nInjected: yes"})

        with pytest.raises(RegistryError) as info:
            reg(httpx.MockTransport(handler)).search("x")
        assert "\n" not in str(info.value) and "Injected" not in str(info.value)


class TestRedirects:
    @pytest.mark.parametrize("target", [
        "https://user:pw@evil.example/x",
        "https://evil.example/x?access_token=abc",
        "https://evil.example/x?api_key=abc",
        f"https://evil.example/{TOKEN}/x",
        f"https://evil.example/x?q={TOKEN}",
    ])
    def test_credential_looking_redirect_is_not_followed(self, target: str) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(302, headers={"Location": target})

        with pytest.raises(RegistryError) as info:
            reg(httpx.MockTransport(handler)).search("x")
        assert info.value.code == "AAM_UNSAFE_REDIRECT"
        assert len(seen) == 1
        assert TOKEN not in str(info.value) and "pw@" not in str(info.value)

    def test_registry_url_with_userinfo_is_rejected(self) -> None:
        with pytest.raises(RegistryError) as info:
            HttpRegistry("r", "https://user:pw@registry.example.com", token=TOKEN)
        assert "pw" not in str(info.value)

    def test_scheme_or_port_change_drops_credentials(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if len(seen) == 1:
                return httpx.Response(302, headers={"Location": "https://registry.example.com:8443/api/v1/packages"})
            if len(seen) == 2:
                return httpx.Response(302, headers={"Location": "http://registry.example.com/api/v1/packages"})
            return httpx.Response(200, json={"packages": [], "total": 0, "page": 1, "pages": 0})

        reg(httpx.MockTransport(handler)).search("x")
        assert "authorization" in seen[0].headers
        assert all("authorization" not in r.headers for r in seen[1:])


class TestLogging:
    def test_redact_function(self) -> None:
        register_secret(TOKEN)
        assert TOKEN not in redact(f"x {TOKEN} y")
        assert redact("Authorization: Bearer abc.def-123") == "Authorization: Bearer ***"
        assert "hunter2" not in redact("https://h/x?access_token=hunter2&a=1")

    def test_log_records_are_redacted_at_the_output_boundary(self, caplog: pytest.LogCaptureFixture) -> None:
        install_log_redaction()
        register_secret(TOKEN)
        caplog.set_level(logging.DEBUG)
        logging.getLogger("some.library").debug("sent header %s", {"authorization": f"Bearer {TOKEN}"})
        logging.getLogger("some.library").warning("url https://h/p?token=%s", TOKEN)
        assert TOKEN not in caplog.text

    def test_http_library_debug_logs_are_silenced(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG)
        stub = StubRegistry()
        stub.add("@acme/hello", "1.0.0")
        reg(stub).search("hello")
        assert "HTTP Request" not in caplog.text
        assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
        assert logging.getLogger("httpcore").getEffectiveLevel() >= logging.WARNING

    def test_verbose_cli_does_not_enable_library_debug(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from click.testing import CliRunner

        from aam_cli.main import cli

        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.chdir(tmp_path)
        CliRunner().invoke(cli, ["-v", "whoami", "--registry", "https://r.example"])
        assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
        assert logging.getLogger("httpcore").getEffectiveLevel() >= logging.WARNING


SHORT = "ab12c"


class TestShortTokens:
    def test_a_short_token_echoed_bare_is_removed_from_the_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"error": "invalid_request", "message": f"unknown credential {SHORT} given"})

        r = HttpRegistry("r", URL, token=SHORT, transport=httpx.MockTransport(handler))
        with pytest.raises(RegistryError) as info:
            r.search("x")
        assert SHORT not in str(info.value)

    def test_a_short_token_is_removed_from_log_records(self, caplog: pytest.LogCaptureFixture) -> None:
        HttpRegistry("r", URL, token=SHORT)
        caplog.set_level(logging.DEBUG)
        logging.getLogger("some.library").warning("echo: %s", SHORT)
        assert SHORT not in caplog.text


class TestEncodedReflections:
    @pytest.mark.parametrize("target", [
        "https://evil.example/%53YNTHETIC-TOKEN-9f8e7d6c5b4a/x",
        "https://evil.example/p?q=SYNTHETIC%2DTOKEN%2D9f8e7d6c5b4a",
        "https://evil.example/p?q=SYNTHETIC%252DTOKEN%252D9f8e7d6c5b4a",
        "https://evil.example/SYNTHETIC-TOKEN-9f8e7d6c5b4a%2Fx",
        "https://evil.example/x#SYNTHETIC-TOKEN-9f8e7d6c5b4a",
        "https://evil.example/x;SYNTHETIC-TOKEN-9f8e7d6c5b4a",
    ])
    def test_encoded_reflection_is_not_followed(self, target: str) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(302, headers={"Location": target})

        with pytest.raises(RegistryError) as info:
            reg(httpx.MockTransport(handler)).search("x")
        assert info.value.code == "AAM_UNSAFE_REDIRECT"
        assert len(seen) == 1


class TestOutputBoundary:
    def test_registry_error_messages_are_redacted_when_built(self) -> None:
        register_secret(TOKEN)
        assert TOKEN not in str(RegistryError("AAM_X", f"bad {TOKEN}"))

    def test_archive_diagnostics_do_not_echo_a_token_in_a_member_name(self, tmp_path: Path) -> None:
        import io
        import tarfile

        from aam_cli.utils.archive import extract_archive_checked

        register_secret(TOKEN)
        arc = tmp_path / "a.aam"
        with tarfile.open(arc, "w:gz") as tar:
            info = tarfile.TarInfo(f"{TOKEN}/../x")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
        with pytest.raises(RegistryError) as info2:
            extract_archive_checked(arc, tmp_path / "out")
        assert TOKEN not in str(info2.value)

    def test_the_cli_error_line_is_redacted(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from click.testing import CliRunner

        import tests.probe_command  # noqa: F401
        from aam_cli.main import LAZY_COMMANDS, cli

        monkeypatch.setitem(LAZY_COMMANDS, "probe", "tests.probe_command:probe")
        register_secret(TOKEN)
        r = CliRunner().invoke(cli, ["probe"])
        assert r.exit_code != 0
        assert TOKEN not in r.output

    def test_formatted_tracebacks_are_redacted(self, caplog: pytest.LogCaptureFixture) -> None:
        install_log_redaction()
        register_secret(TOKEN)
        caplog.set_level(logging.DEBUG)
        try:
            raise ValueError(f"boom {TOKEN}")
        except ValueError:
            logging.getLogger("some.library").exception("failed")
        assert TOKEN not in caplog.text
