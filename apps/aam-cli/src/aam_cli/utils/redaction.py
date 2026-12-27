"""Keep credentials out of text that reaches the user or a log.

Two layers: callers redact the strings they build themselves, and a log record
factory redacts every record when it is created (defence in depth for library
output). Known tokens are registered by the HTTP client; token-looking
patterns (``Bearer ...``, ``token=...`` in URLs) are always removed.
"""

import logging
import re
import threading
import traceback

_LOCK = threading.Lock()
_SECRETS: set[str] = set()
_BEARER = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+")
_QUERY_SECRET = re.compile(
    r"(?i)([?&;](?:access_token|token|api_key|apikey|key|password|secret|signature|sig|auth)=)[^&\s'\"]+"
)
_INSTALLED = False

SECRET_QUERY_NAMES = frozenset(
    {"access_token", "token", "api_key", "apikey", "key", "password", "secret", "signature", "sig", "auth"}
)


def register_secret(value: str | None) -> None:
    """Remember a credential so it is removed from every later message."""
    if value:
        with _LOCK:
            _SECRETS.add(value)


def clear_secrets() -> None:
    """Forget every registered credential (tests)."""
    with _LOCK:
        _SECRETS.clear()


def redact(text: str) -> str:
    """Replace registered secrets and token-looking patterns in *text*."""
    with _LOCK:
        secrets_now = sorted(_SECRETS, key=len, reverse=True)
    for secret in secrets_now:
        text = text.replace(secret, "***")
    text = _BEARER.sub(lambda m: f"{m.group(1)} ***", text)
    return _QUERY_SECRET.sub(lambda m: f"{m.group(1)}***", text)


def install_log_redaction() -> None:
    """Redact every log record at creation. Safe to call more than once."""
    global _INSTALLED
    with _LOCK:
        if _INSTALLED:
            return
        _INSTALLED = True
    previous = logging.getLogRecordFactory()

    def factory(*args: object, **kwargs: object) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        try:
            record.msg = redact(record.getMessage())
            record.args = None
            if record.exc_info and record.exc_info[0] is not None:
                # Formatters reuse exc_text, so the traceback text is redacted once, here.
                record.exc_text = redact("".join(traceback.format_exception(*record.exc_info)).rstrip("\n"))
        except Exception:  # never let logging break the program
            pass
        return record

    logging.setLogRecordFactory(factory)


def silence_http_library_logs() -> None:
    """Keep httpx/httpcore from logging request lines, headers and full URLs."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
