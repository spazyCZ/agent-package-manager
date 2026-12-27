"""Errors raised by registry clients.

Every error carries a stable ``AAM_*`` code. The contract's error bodies
(``{"error": ..., "message": ...}``) are mapped to these codes in one place.
"""

from aam_cli.utils.redaction import redact

################################################################################
#                                                                              #
# CODE MAPPING                                                                 #
#                                                                              #
################################################################################

# Contract error name -> AAM error code
CONTRACT_ERROR_CODES: dict[str, str] = {
    "package_not_found": "AAM_PACKAGE_NOT_FOUND",
    "version_not_found": "AAM_VERSION_NOT_FOUND",
    "token_not_found": "AAM_TOKEN_NOT_FOUND",
    "version_exists": "AAM_VERSION_EXISTS",
    "invalid_manifest": "AAM_MANIFEST_INVALID",
    "invalid_archive": "AAM_ARCHIVE_INVALID",
    "checksum_mismatch": "AAM_CHECKSUM_MISMATCH",
    "signature_invalid": "AAM_SIGNATURE_INVALID",
    "unauthorized": "AAM_AUTH_REQUIRED",
    "forbidden": "AAM_FORBIDDEN",
    "rate_limited": "AAM_RATE_LIMITED",
    "invalid_request": "AAM_INVALID_ARGUMENT",
    "version_yanked": "AAM_VERSION_YANKED",
    "account_exists": "AAM_ACCOUNT_EXISTS",
    "archive_too_large": "AAM_ARCHIVE_TOO_LARGE",
    "unsupported_media_type": "AAM_UNSUPPORTED_MEDIA",
    "client_too_old": "AAM_CLIENT_TOO_OLD",
    "internal_error": "AAM_REGISTRY_ERROR",
}

################################################################################
#                                                                              #
# EXCEPTIONS                                                                   #
#                                                                              #
################################################################################


class RegistryError(Exception):
    """A registry request failed.

    Attributes:
        code: Stable ``AAM_*`` error code.
        message: Human-readable text (never contains credentials).
        status: HTTP status when the error came from a response.
    """

    def __init__(self, code: str, message: str, status: int | None = None) -> None:
        message = redact(message)
        self.code = code
        self.message = message
        self.status = status
        super().__init__(f"[{code}] {message}")


class PackageNotFoundError(RegistryError, KeyError):
    """Package or version is absent (or concealed) in the registry.

    Also a :class:`KeyError`, as the ``Registry`` protocol promises.
    """

    def __str__(self) -> str:
        return Exception.__str__(self)


class ChecksumMismatchError(RegistryError):
    """Downloaded bytes do not match the published SHA-256."""

    def __init__(self, message: str) -> None:
        super().__init__("AAM_CHECKSUM_MISMATCH", message)


def error_from_contract(
    status: int,
    error: str | None,
    message: str | None,
) -> RegistryError:
    """Build the error for a contract error body.

    Args:
        status: HTTP status of the response.
        error: Value of the body's ``error`` field, if any.
        message: Value of the body's ``message`` field, if any.

    Returns:
        The matching :class:`RegistryError` subclass.
    """
    code = CONTRACT_ERROR_CODES.get(error or "")
    if code is None:
        code = {
            401: "AAM_AUTH_REQUIRED",
            403: "AAM_FORBIDDEN",
            404: "AAM_PACKAGE_NOT_FOUND",
            429: "AAM_RATE_LIMITED",
        }.get(status, "AAM_REGISTRY_ERROR")

    text = message or f"Registry answered HTTP {status}"
    if status == 401:
        text += " (the registry requires a valid token: set token_env or run 'aam login')"
    elif status == 403:
        text += " (the token is valid but not allowed to do this)"

    if code in ("AAM_PACKAGE_NOT_FOUND", "AAM_VERSION_NOT_FOUND"):
        return PackageNotFoundError(code, text, status)
    return RegistryError(code, text, status)
