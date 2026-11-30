"""One small HTTP helper over urllib, so every network call fails the same way."""

from __future__ import annotations

import http.client
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass

from resticbackups3 import __version__
from resticbackups3.errors import Rbs3Error

USER_AGENT = f"resticbackups3/{__version__}"
TRACE_URL = "https://cloudflare.com/cdn-cgi/trace"


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes


class Unreachable(Rbs3Error):
    """No HTTP answer at all: DNS, TLS, a refused connection or a timeout."""


def _reason(e: BaseException) -> str:
    reason = getattr(e, "reason", e)
    return str(reason) or type(reason).__name__


def request(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 20,
) -> Response:
    """Send one request. Any HTTP status is a Response; no answer at all raises Unreachable."""
    req = urllib.request.Request(
        url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})}, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return Response(r.status, r.read())
    except urllib.error.HTTPError as e:  # a status >= 400 is an answer, not a failure here
        with e:
            return Response(e.code, e.read())
    except (OSError, http.client.HTTPException) as e:  # URLError is an OSError
        raise Unreachable(_reason(e)) from None


def parse_trace(text: str) -> str | None:
    """The `ip=` line of Cloudflare's /cdn-cgi/trace answer."""
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key == "ip" and value.strip():
            return value.strip()
    return None


def public_ip() -> str | None:
    """This machine's public IP as Cloudflare sees it, or None if that cannot be found out."""
    try:
        r = request("GET", TRACE_URL, timeout=5)
    except Unreachable:
        return None
    return parse_trace(r.body.decode("utf-8", "replace")) if r.status == 200 else None
