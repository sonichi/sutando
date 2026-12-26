# GENERATED FROM src/same_host_open.py: edit that file, then
# run: python3 tools/sync_gateway_credentials.py
"""Open a request that stays on the host it was made for.

A redirect is followed only to the same host over https; any other one is the answer itself, an HTTPError.
Used for every request that carries the gateway's sign-in; vendored into packages/ag2-sparrow.
"""
from __future__ import annotations

import urllib.parse
import urllib.request


class SameHostRedirects(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to the host the request was for, over https; any other 3xx is an HTTPError,
    a failed answer like the rest."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        follow = super().redirect_request(req, fp, code, msg, headers, newurl)
        # full_url, not req.host: a proxy replaces the latter by its own.
        asked = urllib.parse.urlsplit(req.full_url)
        same = (follow is not None and follow.type == "https"
                and _host_port(follow.host, "https") == _host_port(asked.netloc, asked.scheme))
        return follow if same else None


def _host_port(netloc: "str | None", scheme: str) -> str:
    """The host and port asked, without the scheme's own port."""
    return (netloc or "").lower().removesuffix(":443" if scheme == "https" else ":80")


def urlopen(req: urllib.request.Request, timeout: float):
    """urllib's urlopen, with that rule."""
    return urllib.request.build_opener(SameHostRedirects).open(req, timeout=timeout)
