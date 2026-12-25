"""Transport failure evidence, independent of providers, sessions and the kernel."""

from __future__ import annotations

import errno
import http.client
import re
import socket
import ssl
import urllib.error


_NETWORK_ERRNOS = frozenset({
    errno.ENETDOWN, errno.ENETUNREACH, errno.ENETRESET, errno.EHOSTUNREACH,
    errno.ECONNREFUSED, errno.ECONNRESET, errno.ECONNABORTED, errno.ETIMEDOUT,
    errno.EPIPE, errno.ENOTCONN,
})

# For older callers with only a diagnostic. Match the entire reason, not words
# in an HTTP error, policy decision, tool result, or model-generated prose.
_REASON = re.compile(
    r"(?:\[(?:Errno|WinError) -?\d+\] )?(?:"
    r"offline|(?:network|internet)(?: is)? (?:offline|unreachable|down|unavailable)|"
    r"no (?:internet|network) connection|no route to host|host is (?:unreachable|down)|"
    r"(?:network |internet )?connection (?:refused|reset(?: by peer)?|aborted|lost|timed out)|"
    r"broken pipe|(?:socket|connect|read) (?:timeout|timed out)|the read operation timed out|"
    r"remote end closed connection without response|(?:remote|server) disconnected|"
    r"temporary failure in name resolution|name or service not known|"
    r"nodename nor servname provided, or not known|getaddrinfo failed|"
    r"dns (?:lookup|resolution) failed|e(?:netunreach|hostunreach|connrefused|connreset)"
    r")\.?", re.IGNORECASE,
)


def _network_reason(message: str) -> bool:
    text = message.strip()
    if text.startswith("[API error: ") and text.endswith("]"):
        text = text.removeprefix("[API error: ")[:-1].strip()
    if text.startswith("<urlopen error ") and text.endswith(">"):
        text = text.removeprefix("<urlopen error ")[:-1].strip()
        if text.lower() == "timed out":
            return True
    return _REASON.fullmatch(text) is not None


def is_outage(error: object) -> bool:
    """Recognize lost transport, never general retryability or an HTTP status.

    A structured verdict (including False) takes precedence over diagnostics.
    Do not traverse exception contexts: e.g. auth recovery may fail for an
    entirely different reason than the request that started it.
    """
    if isinstance(error, dict):
        if "network_error" in error:
            return error["network_error"] is True
        error = error.get("error")
    if isinstance(error, str):
        return _network_reason(error)
    if not isinstance(error, BaseException) or isinstance(error, urllib.error.HTTPError):
        return False
    if hasattr(error, "network_error"):
        return error.network_error is True
    if isinstance(error, urllib.error.URLError):
        return error.reason in ("timed out", "refused") or is_outage(error.reason)
    if isinstance(error, (ConnectionError, socket.gaierror, http.client.IncompleteRead, ssl.SSLEOFError)):
        return True
    if isinstance(error, (ssl.SSLError, http.client.HTTPException, PermissionError)):
        return False
    if isinstance(error, OSError) and error.errno is not None:
        return error.errno in _NETWORK_ERRNOS
    if isinstance(error, (TimeoutError, socket.timeout)) and str(error).lower() in ("", "timed out"):
        return True
    return _network_reason(str(error))
