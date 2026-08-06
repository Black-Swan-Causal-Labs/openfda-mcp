"""Shared HTTP layer for every openFDA call in this package.

The single most important thing this module does is **distinguish a genuine
absence from a failed request**.

That distinction is not academic. In the project this server was built for, an
earlier version of the device helper swallowed every exception and returned
``None``, which the caller could not tell apart from "openFDA has no such
record". A one-off ``ReadTimeout`` on a single application number was therefore
cached as a real miss and never retried, silently blanking two fields on that
record for weeks. Cached failures are indistinguishable from real absences and
are the worst kind of silent data loss.

So, the contract here:

* a genuine "not found" (HTTP 404, or 200 with an empty ``results`` array)
  returns ``None`` — callers may cache that;
* a transient failure (timeout, connection error, 429, 5xx) is **retried** with
  exponential backoff and, if it still fails, raises :class:`OpenFDATransientError`
  — callers must **not** cache that;
* any other 4xx raises :class:`OpenFDARequestError`.

Callers that cache results should key on the exception type, never on ``None``.
"""
from __future__ import annotations

import os
import time
from typing import Any

import requests

BASE = "https://api.fda.gov"

# openFDA occasionally 403s a bare python-requests user agent from some networks.
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

DEFAULT_TIMEOUT = 25
DEFAULT_RETRIES = 3
RETRY_STATUS = {429, 500, 502, 503, 504}


class OpenFDAError(RuntimeError):
    """Base class for every error raised by this package."""


class OpenFDATransientError(OpenFDAError):
    """A request failed repeatedly for a reason that may succeed later.

    Never cache a result derived from this. Retry the call instead.
    """


class OpenFDARequestError(OpenFDAError):
    """The request was rejected for a reason retrying will not fix (4xx)."""


def api_key() -> str | None:
    """Read the key at call time, not import time.

    Import-time capture bakes in whatever the environment looked like when the
    module was first imported, which breaks tests that set the variable and any
    host that populates the environment lazily. The key is optional throughout:
    without it openFDA allows 40 requests/min and 1,000/day; with it, 240/min
    and 120,000/day.
    """
    return os.environ.get("OPENFDA_API_KEY") or None


def request(
    path: str,
    params: dict[str, Any],
    *,
    retries: int = DEFAULT_RETRIES,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any] | None:
    """GET an openFDA endpoint and return parsed JSON, or None if genuinely absent.

    Args:
        path: Endpoint path below the API root, e.g. ``"drug/label.json"``.
        params: Query parameters. The API key is added automatically when set.
        retries: Attempts for transient failures (default 3).
        timeout: Per-request timeout in seconds.

    Returns:
        The parsed JSON body, or ``None`` when openFDA reports no such record.

    Raises:
        OpenFDATransientError: every attempt failed for a retryable reason.
        OpenFDARequestError: the request was rejected (non-404 4xx).
    """
    params = dict(params)
    key = api_key()
    if key:
        params["api_key"] = key

    url = f"{BASE}/{path.lstrip('/')}"
    last: Exception | str | None = None

    for attempt in range(retries):
        try:
            r = requests.get(
                url, params=params, headers={"User-Agent": UA}, timeout=timeout
            )
        except requests.RequestException as exc:
            last = exc
        else:
            # openFDA returns 404 for "no documents matched" — a real answer.
            if r.status_code == 404:
                return None
            if r.status_code in RETRY_STATUS:
                last = f"HTTP {r.status_code}"
            elif not r.ok:
                raise OpenFDARequestError(
                    f"openFDA rejected the request: HTTP {r.status_code} for {url}"
                )
            else:
                try:
                    return r.json()
                except ValueError as exc:
                    # A malformed body is usually a truncated/proxied response.
                    last = exc

        if attempt < retries - 1:
            time.sleep(0.5 * (2**attempt))  # 0.5s, 1s, 2s...

    raise OpenFDATransientError(
        f"openFDA request failed after {retries} attempts ({last}) for {url}. "
        "This is a transient failure — do NOT cache it as a miss."
    )


def first_result(path: str, params: dict[str, Any], **kw: Any) -> dict[str, Any] | None:
    """``request`` plus 'give me the first result, or None if there are none'."""
    body = request(path, params, **kw)
    if not body:
        return None
    results = body.get("results") or []
    return results[0] if results else None
