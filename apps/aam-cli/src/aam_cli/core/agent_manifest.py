"""Reading and packing packages described by ``package.agent.json`` (UAAPS).

``package.agent.json`` is accepted next to ``aam.yaml``; when a package has
both, ``package.agent.json`` wins. AAM deploys skills and agents from it.
Component types that AAM cannot deploy (commands, rules, hooks, MCP servers)
are reported, and a *required* one stops the install instead of being dropped
silently.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import json
import logging
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from pydantic import field_validator, model_validator

from aam_cli.core.manifest import ArtifactRef, ArtifactsDeclaration, PackageManifest
from aam_cli.core.safepath import UnsafePathError, validate_relative_path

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

AGENT_MANIFEST = "package.agent.json"
MAX_DESCRIPTION = 1024

# Component types AAM cannot deploy yet, with their conventional location.
UNDEPLOYED_COMPONENTS = {
    "commands": "commands",
    "rules": "rules",
    "hooks": "hooks/hooks.json",
    "mcp": "mcp/servers.json",
}

ALWAYS_PACKED = {
    AGENT_MANIFEST, "README", "README.md", "LICENSE", "LICENSE.md", "CHANGELOG", "CHANGELOG.md",
}

################################################################################
#                                                                              #
# MODELS                                                                       #
#                                                                              #
################################################################################


class AgentArtifactRef(ArtifactRef):
    """Artifact entry with the longer description limit of UAAPS."""

    description: str = ""

    @field_validator("description")
    @classmethod
    def validate_description(cls, v: str) -> str:
        if len(v) > MAX_DESCRIPTION:
            raise ValueError(f"Description exceeds {MAX_DESCRIPTION} characters")
        return v


class AgentPackageManifest(PackageManifest):
    """A manifest read from ``package.agent.json``: only name and version are required."""

    description: str = ""

    @field_validator("description")
    @classmethod
    def validate_description(cls, v: str) -> str:
        if len(v) > MAX_DESCRIPTION:
            raise ValueError(f"Description exceeds {MAX_DESCRIPTION} characters")
        return v

    @model_validator(mode="after")
    def validate_has_artifacts(self) -> "AgentPackageManifest":
        """A package without skills and agents is valid (e.g. dependencies only)."""
        return self


################################################################################
#                                                                              #
# LOADING                                                                      #
#                                                                              #
################################################################################


def read_agent_json(path: Path) -> dict[str, Any]:
    """Parse the file and make sure it is a JSON object."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{AGENT_MANIFEST} is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ValueError(f"{AGENT_MANIFEST} must contain a JSON object")
    return data


def load_agent_manifest(path: Path) -> AgentPackageManifest:
    """Load ``package.agent.json`` and map it to AAM's manifest model."""
    data = read_agent_json(path)
    root = path.parent
    fields: dict[str, Any] = {
        key: data[key]
        for key in (
            "name", "version", "description", "license", "repository", "homepage",
            "keywords", "quality",
        )
        if data.get(key) is not None
    }

    author = data.get("author")
    if isinstance(author, dict):
        author = author.get("name") or author.get("email")
    fields["author"] = author

    fields["dependencies"], fields["dependency_registries"] = _dependencies(data)
    fields["artifacts"] = _artifacts(root, data)
    fields["undeployed_components"] = _undeployed_components(root, data)
    return AgentPackageManifest(**fields)


def _dependencies(data: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """Split dependency values into constraints and explicit registries."""
    raw = data.get("dependencies") or {}
    if not isinstance(raw, dict):
        raise ValueError("dependencies must be an object")
    constraints: dict[str, str] = {}
    registries: dict[str, str] = {}
    for name, value in raw.items():
        if isinstance(value, dict):
            version, registry = value.get("version"), value.get("registry")
            if not isinstance(version, str) or not isinstance(registry, str) or not registry:
                raise ValueError(f"Dependency '{name}' needs string values 'version' and 'registry'")
            constraints[name], registries[name] = version, registry
        elif isinstance(value, str):
            constraints[name] = value
        else:
            raise ValueError(f"Dependency '{name}' must be a version range or an object")
    return constraints, registries


def _component_path(data: dict[str, Any], key: str, default: str) -> str:
    value = data.get(key, default)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a relative path")
    cleaned = value.removeprefix("./").rstrip("/")
    try:
        validate_relative_path(cleaned)
    except UnsafePathError as exc:
        raise ValueError(f"{key}: {exc}") from None
    return cleaned


def _artifacts(root: Path, data: dict[str, Any]) -> ArtifactsDeclaration:
    """Declared skills and agents, or the ones found at the conventional paths."""
    declared = data.get("artifacts")
    if declared is None:
        return ArtifactsDeclaration(
            skills=_discover(root, _component_path(data, "skills", "skills"), "SKILL.md"),
            agents=_discover(root, _component_path(data, "agents", "agents"), "agent.yaml"),
        )
    if not isinstance(declared, dict):
        raise ValueError("artifacts must be an object")
    return ArtifactsDeclaration(
        skills=[_ref(entry, "SKILL.md") for entry in declared.get("skills") or []],
        agents=[_ref(entry, "agent.yaml") for entry in declared.get("agents") or []],
    )


def _ref(entry: Any, marker: str) -> AgentArtifactRef:
    """One declared artifact; a path to its main file means the whole directory."""
    if not isinstance(entry, dict):
        raise ValueError("Every artifact entry must be an object with 'name' and 'path'")
    path = entry.get("path")
    if isinstance(path, str) and path.split("/")[-1] == marker and "/" in path:
        path = path.rsplit("/", 1)[0] + "/"
    return AgentArtifactRef(
        name=entry.get("name"),  # type: ignore[arg-type]  # validated by the model
        path=path,  # type: ignore[arg-type]
        description=entry.get("description") or "",
    )


def _discover(root: Path, folder: str, marker: str) -> list[ArtifactRef]:
    return [
        AgentArtifactRef(name=found.parent.name, path=f"{folder}/{found.parent.name}/")
        for found in sorted((root / folder).glob(f"*/{marker}"))
    ]


def _undeployed_components(root: Path, data: dict[str, Any]) -> dict[str, str]:
    """Component types in the package that AAM cannot deploy -> required | optional."""
    levels = data.get("componentRequirements") or {}
    if not isinstance(levels, dict) or any(
        level not in ("required", "optional") for level in levels.values()
    ):
        raise ValueError("componentRequirements values must be 'required' or 'optional'")
    declared = data.get("artifacts")
    found: dict[str, str] = {}
    for kind, default in UNDEPLOYED_COMPONENTS.items():
        present = isinstance(data.get(kind), dict)  # declared inline
        if not present:
            location = root / _component_path(data, kind, default)
            present = location.is_file() or (location.is_dir() and any(location.iterdir()))
        if isinstance(declared, dict) and declared.get(kind):
            present = True
        if present:
            found[kind] = levels.get(kind, "required" if kind == "hooks" else "optional")
    return found


################################################################################
#                                                                              #
# PACKING                                                                      #
#                                                                              #
################################################################################


def _glob_match(parts: list[str], pattern: list[str]) -> bool:
    """Match path segments against a glob where ``**`` spans any number of segments."""
    if not pattern:
        return not parts
    if pattern[0] == "**":
        return any(_glob_match(parts[i:], pattern[1:]) for i in range(len(parts) + 1))
    return bool(parts) and fnmatchcase(parts[0], pattern[0]) and _glob_match(parts[1:], pattern[1:])


def select_files(root: Path, candidates: list[str]) -> list[str]:
    """Apply the manifest's ``files`` globs to *candidates* (paths relative to *root*).

    Raises:
        ValueError: If a pattern is unsafe or a declared artifact would be left out.
    """
    path = root / AGENT_MANIFEST
    patterns = read_agent_json(path).get("files")
    if patterns is None:
        return candidates
    if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
        raise ValueError("files must be a list of glob patterns")
    split: list[list[str]] = []
    for pattern in patterns:
        parts = pattern.removeprefix("./").split("/")
        if pattern.startswith(("/", "!")) or ".." in parts:
            raise ValueError(f"files: unsupported pattern '{pattern}'")
        if parts[-1] == "":
            parts[-1] = "**"
        split.append(parts)

    selected = [
        c for c in candidates
        if c in ALWAYS_PACKED or any(_glob_match(c.split("/"), p) for p in split)
    ]
    dropped = set(candidates) - set(selected)
    for _, ref in load_agent_manifest(path).all_artifacts:
        prefix = ref.path.removeprefix("./").rstrip("/")
        lost = sorted(d for d in dropped if d == prefix or d.startswith(prefix + "/"))
        if lost:
            raise ValueError(f"files leaves out '{lost[0]}', which belongs to artifact '{ref.name}'")
    return selected
