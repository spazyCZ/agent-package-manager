"""In-memory stub of a registry that speaks the open contract (``/api/v1``).

Every JSON body it produces is validated against the contract schemas, so a
drift between the stub (and therefore the client's expectations) and the
contract fails the test run.
"""

import hashlib
import io
import json
import re
import tarfile
from pathlib import Path
from typing import Any

import httpx
import yaml
from jsonschema import Draft202012Validator

SCHEMAS_PATH = Path(__file__).parent / "contract" / "registry-v1" / "schemas.yaml"
_SCHEMAS: dict[str, Any] = yaml.safe_load(SCHEMAS_PATH.read_text(encoding="utf-8"))


def validate_contract(schema_name: str, body: Any) -> None:
    """Raise ``jsonschema.ValidationError`` if *body* does not match the schema."""
    schema = {"$ref": f"#/{schema_name}", **_SCHEMAS}
    Draft202012Validator(schema).validate(body)


def make_archive(
    name: str, version: str, files: dict[str, str] | None = None,
    agent_json: dict[str, Any] | None = None, dependencies: dict[str, str] | None = None,
) -> bytes:
    """Build a tar.gz package archive with one skill and an aam.yaml.

    With *agent_json* the manifest is a package.agent.json with these extra fields.
    """
    short = name.split("/")[-1]
    files = files or {f"skills/{short}/SKILL.md": f"# {short} {version}\n"}
    manifest = (
        f"name: \"{name}\"\nversion: {version}\ndescription: Test package\nauthor: t\n"
        f"license: MIT\nartifacts:\n  skills:\n    - name: {short}\n"
        f"      path: skills/{short}/\n      description: A skill\n"
        f"dependencies: {json.dumps(dependencies or {})}\n"
    )
    manifest_name = "aam.yaml"
    if agent_json is not None:
        manifest_name = "package.agent.json"
        body = {"name": name, "version": version, "dependencies": dependencies or {}, **agent_json}
        manifest = json.dumps(body)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, text in {manifest_name: manifest, **files}.items():
            data = text.encode()
            info = tarfile.TarInfo(path)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class StubRegistry:
    """Callable httpx handler. ``requests`` records what the client sent."""

    def __init__(self, token: str | None = None) -> None:
        self.token = token
        self.packages: dict[str, dict[str, dict[str, Any]]] = {}
        self.tags: dict[str, dict[str, str]] = {}
        self.requests: list[httpx.Request] = []
        self.tamper_header = False
        self.tamper_body = False
        self.omit_header = False
        self.redirect_download_to: str | None = None
        self.required_headers: dict[str, str] = {}
        self.publish_error: tuple[int, str] | None = None
        self.review_first = False  # accept a publish without listing the version
        self.publish_checksum: str | None = None

    def add(
        self, name: str, version: str, yanked: bool = False, files: dict[str, str] | None = None,
        latest: bool = True, agent_json: dict[str, Any] | None = None,
        dependencies: dict[str, str] | None = None, listed_dependencies: dict[str, str] | None = None,
    ) -> bytes:
        data = make_archive(name, version, files, agent_json, dependencies)
        self.packages.setdefault(name, {})[version] = {
            "data": data, "yanked": yanked,
            "dependencies": listed_dependencies or dependencies or {},
        }
        if latest and not yanked:
            self.tags.setdefault(name, {})["latest"] = version
        return data

    # -- plumbing ---------------------------------------------------------

    def _json(self, status: int, body: Any, schema: str | None = None) -> httpx.Response:
        if schema and status == 200:
            validate_contract(schema, body)
        headers = {"X-AAM-API-Version": "1", "Cache-Control": "no-store"}
        if status == 401:
            headers["WWW-Authenticate"] = "Bearer"
        return httpx.Response(status, json=body, headers=headers)

    def _err(self, status: int, error: str, message: str) -> httpx.Response:
        validate_contract("Error", {"error": error, "message": message})
        return self._json(status, {"error": error, "message": message})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if self.token is not None and request.headers.get("authorization") != f"Bearer {self.token}":
            return self._err(401, "unauthorized", "Missing or invalid token")
        for key, value in self.required_headers.items():
            if request.headers.get(key) != value:
                return self._err(400, "invalid_request", "organization header required")
        if path == "/other/archive":
            return httpx.Response(200, content=b"x", headers={"X-Checksum-SHA256": "0" * 64})
        m = re.fullmatch(r"/api/v1/packages(?:/(.+))?", path)
        if not m:
            return self._err(404, "package_not_found", "Not found")
        rest = m.group(1)
        if rest is None:
            return self._publish(request) if request.method == "POST" else self._search(request)
        parts = rest.split("/")
        name = "/".join(parts[:2]) if parts[0].startswith("@") else parts[0]
        tail = parts[2:] if parts[0].startswith("@") else parts[1:]
        if name not in self.packages:
            return self._err(404, "package_not_found", f"Package {name} not found")
        if not tail:
            return self._package(name)
        if tail == ["versions"]:
            return self._versions(name)
        if tail == ["tags"]:
            return self._json(200, {"package": name, "tags": self.tags.get(name, {})}, "TagList")
        version = tail[0]
        if version not in self.packages[name]:
            return self._err(404, "version_not_found", f"Version {version} not found")
        if len(tail) == 1:
            return self._version(name, version)
        return self._download(name, version)

    def _publish(self, request: httpx.Request) -> httpx.Response:
        if self.publish_error:
            status, error = self.publish_error
            return self._err(status, error, "refused by the registry")
        assert request.headers["content-type"].startswith("multipart/form-data; boundary=")
        boundary = request.headers["content-type"].split("boundary=")[1].encode()
        part = request.content.split(b"--" + boundary)[1]
        head, data = part.split(b"\r\n\r\n", 1)
        assert b'name="archive"' in head
        data = data.removesuffix(b"\r\n")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            member = next(m for m in tar if m.name in ("package.agent.json", "aam.yaml"))
            manifest = yaml.safe_load(tar.extractfile(member).read())  # type: ignore[union-attr]
        name, version = manifest["name"], manifest["version"]
        if version in self.packages.get(name, {}):
            return self._err(409, "version_exists", f"{name}@{version} already exists")
        if not self.review_first:
            self.packages.setdefault(name, {})[version] = {
                "data": data, "yanked": False, "dependencies": manifest.get("dependencies") or {},
            }
        body = {
            "name": name, "version": version, "published_at": "2026-01-01T00:00:00Z",
            "checksum": {"sha256": self.publish_checksum or hashlib.sha256(data).hexdigest()},
            "url": f"/api/v1/packages/{name}/{version}",
        }
        validate_contract("Published", body)
        return self._json(201, body)

    def _summary(self, name: str) -> dict[str, Any]:
        return {
            "name": name, "scope": name.split("/")[0][1:] if name.startswith("@") else "",
            "description": "Test package", "author": "t",
            "latest_version": self.tags.get(name, {}).get("latest"),
            "keywords": [], "artifact_types": ["skill"], "downloads": 0,
            "updated_at": "2026-01-01T00:00:00Z",
        }

    def _search(self, request: httpx.Request) -> httpx.Response:
        q = request.url.params.get("q", "").lower()
        hits = [self._summary(n) for n in sorted(self.packages) if q in n.lower()]
        return self._json(200, {"packages": hits, "total": len(hits), "page": 1, "pages": 1 if hits else 0}, "SearchResult")

    def _vs(self, name: str) -> list[dict[str, Any]]:
        from packaging.version import Version

        order = sorted(self.packages[name], key=Version, reverse=True)
        return [
            {"version": v, "published_at": "2026-01-01T00:00:00Z", "yanked": self.packages[name][v]["yanked"]}
            for v in order
        ]

    def _package(self, name: str) -> httpx.Response:
        body = {
            **{k: v for k, v in self._summary(name).items() if k not in ("artifact_types", "downloads")},
            "license": "MIT", "repository": None, "homepage": None,
            "created_at": "2026-01-01T00:00:00Z", "owners": ["t"], "versions": self._vs(name),
        }
        return self._json(200, body, "Package")

    def _versions(self, name: str) -> httpx.Response:
        return self._json(200, {"name": name, "versions": self._vs(name)}, "VersionList")

    def _digest(self, name: str, version: str) -> str:
        return hashlib.sha256(self.packages[name][version]["data"]).hexdigest()

    def _version(self, name: str, version: str) -> httpx.Response:
        entry = self.packages[name][version]
        body = {
            "name": name, "scope": name.split("/")[0][1:] if name.startswith("@") else "",
            "version": version, "description": "Test package", "author": "t", "license": "MIT",
            "repository": None, "published_at": "2026-01-01T00:00:00Z", "yanked": entry["yanked"],
            "checksum": {"sha256": self._digest(name, version)}, "dependencies": entry["dependencies"],
            "artifacts": {"agents": [], "skills": [{"name": name.split("/")[-1], "description": "A skill"}], "prompts": [], "instructions": []},
            "download_url": f"/api/v1/packages/{name}/{version}/download",
            "archive_size": len(entry["data"]),
            "dist_tags": [t for t, v in self.tags.get(name, {}).items() if v == version],
        }
        return self._json(200, body, "VersionMetadata")

    def _download(self, name: str, version: str) -> httpx.Response:
        if self.redirect_download_to:
            return httpx.Response(302, headers={"Location": self.redirect_download_to})
        data = self.packages[name][version]["data"]
        digest = self._digest(name, version)
        headers = {
            "X-AAM-API-Version": "1", "Content-Type": "application/gzip", "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="{name.split("/")[-1]}-{version}.aam"',
        }
        if not self.omit_header:
            headers["X-Checksum-SHA256"] = "f" * 64 if self.tamper_header else digest
        if self.tamper_body:
            data = data + b"x"
        return httpx.Response(200, content=data, headers=headers)
