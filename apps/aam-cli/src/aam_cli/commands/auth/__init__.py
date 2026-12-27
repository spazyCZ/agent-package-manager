"""Registry credentials: ``aam login``, ``aam logout``, ``aam whoami``.

Tokens are kept per registry URL in ``~/.aam/auth.json`` (mode 0600, created
with that mode, replaced atomically). A token is never printed in full and
never written to a log.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import json
import logging
import os
from pathlib import Path

from aam_cli.utils.paths import get_global_aam_dir

################################################################################
#                                                                              #
# LOGGING                                                                      #
#                                                                              #
################################################################################

logger = logging.getLogger(__name__)

################################################################################
#                                                                              #
# AUTH HELPERS                                                                 #
#                                                                              #
################################################################################


def get_auth_file() -> Path:
    """Return the path of the credentials file."""
    return get_global_aam_dir() / "auth.json"


def normalize_registry_url(url: str) -> str:
    """Key under which a registry's token is stored."""
    return url.strip().rstrip("/")


def _load_auth() -> dict[str, str]:
    """Load ``{registry_url: token}``; an unreadable file counts as empty."""
    path = get_auth_file()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning(f"Cannot read credentials file: {path}")
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


def _save_auth(auth_data: dict[str, str]) -> None:
    """Write the credentials file: mode 0600 from the first byte, then rename."""
    path = get_auth_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(auth_data, fh, indent=2)
    os.replace(tmp, path)
    logger.info(f"Credentials saved: {path}")


def get_token(registry_url: str) -> str | None:
    """Return the stored token for a registry URL, if any."""
    return _load_auth().get(normalize_registry_url(registry_url))


def set_token(registry_url: str, token: str) -> None:
    """Store a token for a registry URL."""
    auth = _load_auth()
    auth[normalize_registry_url(registry_url)] = token
    _save_auth(auth)


def remove_token(registry_url: str) -> bool:
    """Remove the stored token; return whether there was one."""
    auth = _load_auth()
    if auth.pop(normalize_registry_url(registry_url), None) is None:
        return False
    _save_auth(auth)
    return True


def mask_token(token: str) -> str:
    """Show only enough of a token to tell two apart."""
    return "****" if len(token) <= 12 else f"****{token[-2:]}"


################################################################################
#                                                                              #
# RE-EXPORTS                                                                   #
#                                                                              #
################################################################################

from aam_cli.commands.auth.login import login  # noqa: E402
from aam_cli.commands.auth.logout import logout  # noqa: E402
from aam_cli.commands.auth.whoami import whoami  # noqa: E402

__all__ = [
    "get_auth_file",
    "get_token",
    "login",
    "logout",
    "mask_token",
    "remove_token",
    "set_token",
    "whoami",
]
