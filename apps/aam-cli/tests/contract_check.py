"""Validate HTTP exchanges against the pinned registry OpenAPI document.

``ContractTransport`` wraps an httpx transport. For every request the client
makes it finds the OpenAPI operation, checks the method, path parameters,
query parameters and response status, the required response headers and the
JSON body against the operation's schema. Violations are collected in
``violations``; tests assert the list is empty (or non-empty, for the
negative tests that prove drift is detected).
"""

import copy
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
import yaml
from jsonschema import Draft202012Validator

CONTRACT_DIR = Path(__file__).parent / "contract" / "registry-v1"


class Contract:
    """The pinned OpenAPI document with cross-file ``$ref`` s resolved."""

    def __init__(self, directory: Path = CONTRACT_DIR, overrides: dict[str, Any] | None = None) -> None:
        self.files: dict[str, Any] = {
            p.name: yaml.safe_load(p.read_text(encoding="utf-8")) for p in directory.glob("*.yaml")
        }
        if overrides:
            self.files.update(copy.deepcopy(overrides))
        self.doc = self.files["openapi.yaml"]
        self.operations = self._operations()

    # -- reference resolution ------------------------------------------

    def resolve(self, node: Any, current: str = "openapi.yaml", depth: int = 0) -> Any:
        """Return *node* with every ``$ref`` expanded (the files have no cycles)."""
        if depth > 40:
            raise RecursionError("reference cycle in the contract")
        if isinstance(node, list):
            return [self.resolve(n, current, depth + 1) for n in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            ref = node["$ref"]
            file_part, _, pointer = ref.partition("#")
            target_file = Path(file_part).name if file_part else current
            target: Any = self.files[target_file]
            for key in [k for k in pointer.split("/") if k]:
                target = target[key]
            merged = {**self.resolve(target, target_file, depth + 1)}
            merged.update({k: self.resolve(v, current, depth + 1) for k, v in node.items() if k != "$ref"})
            return merged
        return {k: self.resolve(v, current, depth + 1) for k, v in node.items()}

    # -- operations ------------------------------------------------------

    def _operations(self) -> list[dict[str, Any]]:
        ops = []
        for template, item in self.doc["paths"].items():
            shared = self.resolve(item.get("parameters", []))
            for method in ("get", "post", "put", "delete"):
                if method not in item:
                    continue
                op = self.resolve(item[method])
                params = [*shared, *op.get("parameters", [])]
                regex = re.compile(
                    "^" + re.sub(r"\{(\w+)\}", lambda m: f"(?P<{m.group(1)}>[^/]+)", re.escape(template).replace(r"\{", "{").replace(r"\}", "}")) + "$"
                )
                ops.append({
                    "id": op["operationId"], "method": method.upper(), "template": template,
                    "regex": regex, "params": params, "responses": op["responses"],
                })
        return ops

    def match(self, method: str, path: str) -> tuple[dict[str, Any], dict[str, str]] | None:
        """Find the operation for a request; path parameters must satisfy their schemas."""
        path = unquote(path)
        for op in self.operations:
            if op["method"] != method:
                continue
            m = op["regex"].match(path)
            if not m:
                continue
            values = m.groupdict()
            ok = True
            for p in op["params"]:
                if p["in"] == "path" and not Draft202012Validator(p["schema"]).is_valid(values.get(p["name"], "")):
                    ok = False
            if ok:
                return op, values
        return None


class ContractTransport(httpx.BaseTransport):
    """Wraps *inner* and records every deviation from the contract."""

    def __init__(self, inner: httpx.BaseTransport | Any, contract: Contract | None = None) -> None:
        self.inner = inner if isinstance(inner, httpx.BaseTransport) else httpx.MockTransport(inner)
        self.contract = contract or Contract()
        self.violations: list[str] = []
        self.operations_seen: set[str] = set()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self.inner.handle_request(request)
        response.read()
        self._check(request, response)
        return response

    def _check(self, request: httpx.Request, response: httpx.Response) -> None:
        url = urlsplit(str(request.url))
        if not url.path.startswith("/api/v1/") and url.path != "/health":
            return  # not a registry operation (e.g. a foreign host in a redirect test)
        found = self.contract.match(request.method, url.path)
        label = f"{request.method} {url.path}"
        if found is None:
            self.violations.append(f"{label}: no such operation in the contract")
            return
        op, _ = found
        self.operations_seen.add(op["id"])
        allowed_query = {p["name"]: p for p in op["params"] if p["in"] == "query"}
        for name, value in request.url.params.multi_items():
            if name not in allowed_query:
                self.violations.append(f"{label}: query parameter {name!r} is not in the contract")
            elif not Draft202012Validator(allowed_query[name]["schema"]).is_valid(
                _coerce(value, allowed_query[name]["schema"])
            ):
                self.violations.append(f"{label}: query parameter {name}={value!r} violates its schema")
        present = {k for k, _ in request.url.params.multi_items()}
        for pname, p in allowed_query.items():
            if p.get("required") and pname not in present:
                self.violations.append(f"{label}: required query parameter {pname!r} is missing")
        spec = op["responses"].get(str(response.status_code))
        if spec is None:
            self.violations.append(f"{label}: status {response.status_code} is not declared")
            return
        for hname, h in (spec.get("headers") or {}).items():
            value = response.headers.get(hname)
            if value is None:
                if h.get("required"):
                    self.violations.append(f"{label}: required response header {hname} is missing")
                continue
            schema = h.get("schema")
            if schema and not Draft202012Validator(schema).is_valid(_coerce(value, schema)):
                self.violations.append(
                    f"{label}: response header {hname}={value!r} violates its schema "
                    f"({_describe(schema)})"
                )
        content = spec.get("content") or {}
        ctype = response.headers.get("content-type", "").split(";")[0]
        if "application/json" in content:
            if ctype != "application/json":
                self.violations.append(f"{label}: media type {ctype!r} is not application/json")
            try:
                body = response.json()
            except ValueError:
                self.violations.append(f"{label}: body is not JSON")
                return
            for err in Draft202012Validator(content["application/json"]["schema"]).iter_errors(body):
                self.violations.append(f"{label}: body {list(err.absolute_path)}: {err.message}")
        elif content and ctype not in content:
            self.violations.append(f"{label}: content type {ctype!r} is not declared")
        elif "application/gzip" in content:
            digest = response.headers.get("x-checksum-sha256", "")
            if not re.fullmatch(r"[a-f0-9]{64}", digest):
                self.violations.append(f"{label}: X-Checksum-SHA256 is not a SHA-256 hex digest")


def _describe(schema: dict[str, Any]) -> str:
    if "const" in schema:
        return f"must be {schema['const']}"
    if "pattern" in schema:
        return f"must match {schema['pattern']}"
    return str(schema.get("type", "schema"))


def _coerce(value: str, schema: dict[str, Any]) -> Any:
    if schema.get("type") == "integer":
        try:
            return int(value)
        except ValueError:
            return value
    return value
