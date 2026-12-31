"""HTTP registry client for the open registry contract (``/api/v1``).

Implements the :class:`~aam_cli.registry.base.Registry` interface over
HTTP with ``httpx``. Security rules:

* The token travels only as ``Authorization: Bearer`` to the registry's own
  origin. Redirects are followed by hand and the token (and the organization
  header) is dropped as soon as the target is another origin.
* The token is never put in a URL, a log line or an error text.
* A download is accepted only when the SHA-256 of the received bytes equals
  both the ``X-Checksum-SHA256`` response header and the checksum in the
  version metadata. Anything else is deleted and reported.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import hashlib
import ipaddress
import logging
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlsplit

import httpx

from aam_cli import __version__
from aam_cli.registry.base import PackageIndexEntry, PackageMetadata, PublishReceipt, VersionInfo
from aam_cli.registry.errors import (
    ChecksumMismatchError,
    PackageNotFoundError,
    RegistryError,
    error_from_contract,
)
from aam_cli.utils.naming import parse_package_name, to_filesystem_name
from aam_cli.utils.redaction import (
    SECRET_QUERY_NAMES,
    install_log_redaction,
    redact,
    register_secret,
    silence_http_library_logs,
)

################################################################################
#                                                                              #
# LOGGING                                                                      #
#                                                                              #
################################################################################

logger = logging.getLogger(__name__)

################################################################################
#                                                                              #
# CONSTANTS                                                                    #
#                                                                              #
################################################################################

API_PREFIX = "/api/v1"
DEFAULT_ORGANIZATION_HEADER = "X-Registry-Scope"
MAX_ARCHIVE_BYTES = 50_000_000  # contract limit
MAX_REDIRECTS = 5
MAX_SEARCH_PAGES = 10
PAGE_SIZE = 100
PUBLISH_TIMEOUT = 300.0  # seconds; the registry checks the archive before it answers

################################################################################
#                                                                              #
# HELPERS                                                                      #
#                                                                              #
################################################################################


def _origin(url: str) -> tuple[str, str, int]:
    """Return ``(scheme, host, port)`` of a URL."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port or (443 if scheme == "https" else 80)
    return scheme, (parts.hostname or "").lower(), port


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _package_path(name: str) -> str:
    """URL path of a package: ``@scope/name`` keeps its ``@`` and ``/``."""
    return f"{API_PREFIX}/packages/{quote(name, safe='@/')}"


################################################################################
#                                                                              #
# HTTP REGISTRY                                                                #
#                                                                              #
################################################################################


class HttpRegistry:
    """Registry backend that talks to a server implementing the contract."""

    def __init__(
        self,
        name: str,
        url: str,
        token: str | None = None,
        organization: str | None = None,
        organization_header: str = DEFAULT_ORGANIZATION_HEADER,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        """Create the client.

        Args:
            name: Registry name from the configuration.
            url: Registry origin, e.g. ``https://registry.example.com``.
            token: Bearer token, or ``None`` for anonymous access.
            organization: Optional organization selector (default: none).
            organization_header: Header that carries the selector.
            transport: Optional httpx transport (tests).
            timeout: Per-request timeout in seconds.
        """
        parts = urlsplit(url)
        if parts.username or parts.password:
            raise RegistryError(
                "AAM_INVALID_URL",
                "Registry URLs must not contain credentials; use token_env or 'aam login'.",
            )
        self.name = name
        self.url = url.rstrip("/")
        self._token = token or None
        register_secret(self._token)
        install_log_redaction()
        silence_http_library_logs()
        self._organization = organization or None
        self._organization_header = organization_header or DEFAULT_ORGANIZATION_HEADER
        self._origin = _origin(self.url)
        self._client = httpx.Client(
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
            headers={"Accept": "application/json", "User-Agent": f"aam/{__version__}"},
        )

    def __repr__(self) -> str:
        return f"HttpRegistry(name={self.name!r}, url={self.url!r})"

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    def _headers_for(self, url: str) -> dict[str, str]:
        """Headers for one request; credentials only for the registry's origin."""
        headers: dict[str, str] = {}
        if _origin(url) != self._origin:
            return headers
        if self._token:
            scheme, host, _ = self._origin
            if scheme != "https" and not _is_loopback(host):
                raise RegistryError(
                    "AAM_INSECURE_TRANSPORT",
                    f"Refusing to send a token to {self.url} over plain HTTP. Use https://.",
                )
            headers["Authorization"] = f"Bearer {self._token}"
        if self._organization:
            headers[self._organization_header] = self._organization
        return headers

    def _redact(self, text: str) -> str:
        if self._token:
            text = text.replace(self._token, "***")
        return redact(text)

    def _reflects_token(self, url: str) -> bool:
        """True if the token appears in *url* literally or after up to three rounds of percent-decoding."""
        token = self._token or ""
        seen = url
        for _ in range(4):
            if token in seen or token in seen.replace("+", " "):
                return True
            decoded = unquote(seen)
            if decoded == seen:
                break
            seen = decoded
        return False

    def _check_redirect(self, target: str) -> None:
        """Refuse a redirect that carries credentials in its URL."""
        parts = urlsplit(target)
        query_names = {k.lower() for k, _ in parse_qsl(parts.query, keep_blank_values=True)}
        leaks_token = self._token is not None and self._reflects_token(target)
        if (
            parts.username
            or parts.password
            or query_names & SECRET_QUERY_NAMES
            or leaks_token
            or parts.scheme not in ("http", "https")
        ):
            raise RegistryError(
                "AAM_UNSAFE_REDIRECT",
                "The registry redirected to a URL that carries credentials; not followed.",
            )

    def _send(
        self,
        target: str,
        params: dict[str, Any] | None = None,
        stream: bool = False,
    ) -> httpx.Response:
        """GET *target* (path or URL), following redirects by hand."""
        url = target if "://" in target else f"{self.url}{target}"
        for _ in range(MAX_REDIRECTS + 1):
            request = self._client.build_request(
                "GET", url, params=params, headers=self._headers_for(url)
            )
            params = None
            try:
                response = self._client.send(request, stream=stream)
            except httpx.HTTPError as exc:
                raise RegistryError(
                    "AAM_REGISTRY_UNREACHABLE",
                    f"Cannot reach registry {self.url}: {type(exc).__name__}",
                ) from None
            if response.is_redirect and response.headers.get("location"):
                nxt = urljoin(url, response.headers["location"])
                response.close()
                self._check_redirect(nxt)
                if _origin(nxt) != _origin(url):
                    logger.info("Redirect to another origin: credentials dropped")
                url = nxt
                continue
            self._raise_for_status(response)
            return response
        raise RegistryError("AAM_REGISTRY_ERROR", "Too many redirects from the registry")

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Map an error response to a :class:`RegistryError`."""
        api_version = response.headers.get("X-AAM-API-Version")
        if api_version is not None and not re.fullmatch(r"1(\.[0-9]{1,4})*", api_version):
            response.close()
            shown = api_version if re.fullmatch(r"[0-9]{1,4}", api_version) else "an unknown"
            raise RegistryError(
                "AAM_REGISTRY_INCOMPATIBLE",
                f"Registry speaks API version {shown}; this client supports 1.x.",
            )
        if response.status_code < 400:
            return
        response.read()
        error: str | None = None
        message: str | None = None
        try:
            body = response.json()
            if isinstance(body, dict):
                error = body.get("error") if isinstance(body.get("error"), str) else None
                message = body.get("message") if isinstance(body.get("message"), str) else None
        except ValueError:
            pass
        response.close()
        raise error_from_contract(
            response.status_code, error, self._redact(message) if message else None
        )

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        response = self._send(path, params=params)
        try:
            return response.json()
        except ValueError:
            raise RegistryError(
                "AAM_REGISTRY_ERROR", "Registry returned a body that is not JSON"
            ) from None
        finally:
            response.close()

    # ------------------------------------------------------------------
    # Registry interface
    # ------------------------------------------------------------------

    def search(self, query: str) -> list[PackageIndexEntry]:
        """Search packages (``GET /api/v1/packages?q=``), following pages."""
        entries: list[PackageIndexEntry] = []
        for page in range(1, MAX_SEARCH_PAGES + 1):
            params: dict[str, Any] = {"page": page, "limit": PAGE_SIZE}
            if query:
                params["q"] = query
            body = self._get_json(f"{API_PREFIX}/packages", params)
            for item in body.get("packages", []):
                entries.append(
                    PackageIndexEntry(
                        name=item["name"],
                        description=item.get("description") or "",
                        latest=item.get("latest_version") or "",
                        keywords=item.get("keywords") or [],
                        artifact_types=item.get("artifact_types") or [],
                        updated_at=item.get("updated_at") or "",
                    )
                )
            if page >= int(body.get("pages", 0)):
                break
        return entries

    def get_metadata(self, name: str) -> PackageMetadata:
        """Package metadata with versions (yanked ones flagged) and dist-tags."""
        body = self._get_json(_package_path(name))
        tags = self._get_json(f"{_package_path(name)}/tags").get("tags", {})
        if not tags and body.get("latest_version"):
            tags = {"latest": body["latest_version"]}
        return PackageMetadata(
            name=body["name"],
            description=body.get("description") or "",
            author=body.get("author"),
            license=body.get("license"),
            repository=body.get("repository"),
            keywords=body.get("keywords") or [],
            dist_tags=dict(tags),
            versions=[
                VersionInfo(
                    version=v["version"],
                    published=v.get("published_at", ""),
                    yanked=bool(v.get("yanked", False)),
                )
                for v in body.get("versions", [])
            ],
        )

    def list_versions(self, name: str) -> list[VersionInfo]:
        """All versions, newest first, yanked ones flagged."""
        body = self._get_json(f"{_package_path(name)}/versions")
        return [
            VersionInfo(
                version=v["version"],
                published=v.get("published_at", ""),
                yanked=bool(v.get("yanked", False)),
            )
            for v in body.get("versions", [])
        ]

    def get_versions(self, name: str) -> list[str]:
        """Installable (not yanked) versions, newest first."""
        return [v.version for v in self.list_versions(name) if not v.yanked]

    def get_version_info(self, name: str, version: str) -> dict[str, Any]:
        """Raw version metadata (``GET /api/v1/packages/{name}/{version}``)."""
        body = self._get_json(f"{_package_path(name)}/{quote(version, safe='')}")
        if not isinstance(body, dict):
            raise RegistryError("AAM_REGISTRY_ERROR", "Unexpected version metadata")
        return body

    def get_version(self, name: str, version: str) -> VersionInfo:
        """Metadata of one version, including its checksum and dependencies."""
        body = self.get_version_info(name, version)
        digest = (body.get("checksum") or {}).get("sha256", "")
        dependencies = body.get("dependencies") or {}
        if not isinstance(dependencies, dict) or not all(
            isinstance(v, str) for v in dependencies.values()
        ):
            raise RegistryError("AAM_REGISTRY_ERROR", "Unexpected dependencies in version metadata")
        return VersionInfo(
            version=body.get("version") or version,
            published=body.get("published_at") or "",
            checksum=f"sha256:{digest}" if digest else "",
            size=body.get("archive_size") or 0,
            dependencies=dependencies,
            yanked=bool(body.get("yanked", False)),
        )

    def get_version_checksum(self, name: str, version: str) -> str:
        """Checksum of a version as ``sha256:<hex>`` (from the metadata)."""
        digest = (self.get_version_info(name, version).get("checksum") or {}).get("sha256", "")
        return f"sha256:{digest}" if digest else ""

    def download(self, name: str, version: str, dest: Path) -> Path:
        """Download and verify one version; return the archive path.

        Raises:
            ChecksumMismatchError: bytes differ from the header or the metadata
                checksum, or either is missing. Nothing is left in *dest*.
        """
        info = self.get_version_info(name, version)
        expected = ((info.get("checksum") or {}).get("sha256") or "").lower()
        if not expected:
            raise ChecksumMismatchError(
                f"Registry gave no checksum for {name}@{version}; refusing to install."
            )
        path = info.get("download_url") or f"{_package_path(name)}/{quote(version, safe='')}/download"
        if not str(path).startswith(f"{API_PREFIX}/packages/"):
            raise RegistryError("AAM_REGISTRY_ERROR", "Registry gave an unexpected download URL")

        scope, base = parse_package_name(name)
        if dest.is_symlink():
            raise RegistryError("AAM_UNSAFE_PATH", f"The download folder {dest} is a symlink; refusing to write through it.")
        dest.mkdir(parents=True, exist_ok=True)
        final = dest / f"{to_filesystem_name(scope, base)}-{version}.aam"
        partial = dest / f".{final.name}.part"
        for leaf in (partial, final):
            if leaf.is_symlink():
                raise RegistryError("AAM_UNSAFE_PATH", f"{leaf.name} in the download folder is a symlink; refusing to write through it.")
        partial.unlink(missing_ok=True)  # a stale file of an earlier crashed run

        try:
            digest = hashlib.sha256()
            size = 0
            response = self._send(str(path), stream=True)
            try:
                header = (response.headers.get("X-Checksum-SHA256") or "").lower()
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                with os.fdopen(os.open(partial, flags, 0o600), "wb") as fh:
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > MAX_ARCHIVE_BYTES:
                            raise RegistryError(
                                "AAM_ARCHIVE_TOO_LARGE",
                                f"Archive of {name}@{version} exceeds {MAX_ARCHIVE_BYTES} bytes",
                            )
                        digest.update(chunk)
                        fh.write(chunk)
            except httpx.HTTPError:
                raise RegistryError(
                    "AAM_REGISTRY_UNREACHABLE", "Connection lost during download"
                ) from None
            finally:
                response.close()

            actual = digest.hexdigest()
            label = f"{name}@{version}"
            if not header:
                raise ChecksumMismatchError(f"Download of {label} has no X-Checksum-SHA256 header")
            if actual != header:
                raise ChecksumMismatchError(f"Download of {label} does not match its checksum header")
            if actual != expected:
                raise ChecksumMismatchError(f"Download of {label} does not match the published checksum")
            partial.replace(final)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        logger.info(f"Downloaded and verified: {name}@{version}")
        return final

    def publish(self, archive_path: Path) -> PublishReceipt:
        """Upload an archive (``POST /api/v1/packages``).

        The registry reads name and version from the archive. The upload is never
        repeated or redirected: a published version is immutable.

        Raises:
            RegistryError: If the upload is refused or the answer does not
                confirm the bytes that were sent.
        """
        size = archive_path.stat().st_size
        if size > MAX_ARCHIVE_BYTES:
            raise RegistryError(
                "AAM_ARCHIVE_TOO_LARGE",
                f"{archive_path.name} has {size} bytes; the registry accepts {MAX_ARCHIVE_BYTES}.",
            )
        if not self._token:
            raise RegistryError(
                "AAM_AUTH_REQUIRED",
                f"Publishing to '{self.name}' requires a token: set token_env or run 'aam login'.",
            )
        data = archive_path.read_bytes()
        expected = hashlib.sha256(data).hexdigest()
        url = f"{self.url}{API_PREFIX}/packages"
        try:
            response = self._client.post(
                url,
                files={"archive": (archive_path.name, data, "application/gzip")},
                headers=self._headers_for(url),
                timeout=PUBLISH_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            raise RegistryError(
                "AAM_REGISTRY_UNREACHABLE",
                f"No answer from registry {self.url} ({type(exc).__name__}). The version may or "
                "may not have been published; check it before you try again.",
            ) from None
        if response.is_redirect:
            raise RegistryError(
                "AAM_UNSAFE_REDIRECT",
                "The registry redirected the upload; not followed. Check the registry URL.",
            )
        self._raise_for_status(response)

        try:
            body = response.json()
            receipt = PublishReceipt(
                name=body["name"], version=body["version"],
                checksum=f"sha256:{body['checksum']['sha256']}".lower(),
            )
        except (ValueError, KeyError, TypeError):
            raise RegistryError(
                "AAM_REGISTRY_ERROR", "The registry did not confirm the publish as expected"
            ) from None
        if receipt.checksum != f"sha256:{expected}":
            raise ChecksumMismatchError(
                f"The registry stored {receipt.name}@{receipt.version} with another checksum "
                "than the uploaded archive."
            )
        receipt.listed = self._is_listed(receipt.name, receipt.version)
        logger.info(f"Published {receipt.name}@{receipt.version} to registry '{self.name}'")
        return receipt

    def _is_listed(self, name: str, version: str) -> bool | None:
        """Whether a new version is already visible (a registry may review it first)."""
        try:
            return version in self.get_versions(name)
        except PackageNotFoundError:
            return False
        except RegistryError:
            return None  # e.g. the token may publish but not read

    def close(self) -> None:
        """Close the underlying connection pool."""
        self._client.close()


__all__ = ["HttpRegistry", "PackageNotFoundError"]
