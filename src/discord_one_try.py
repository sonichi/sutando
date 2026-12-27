"""One post to Discord is tried once. discord.py by itself posts a message again after a server error or a cut
connection, up to four times, though the first may have arrived. Its public trace hook ends that: the second request of
one send does not go out, and the send ends as unclear. After "too many requests", a plain no, the library may go on.
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Optional

_SEND: "ContextVar[Optional[dict]]" = ContextVar("discord_send", default=None)


class SendNotRepeated(Exception):
    """A message was about to be posted again after a try that may have arrived."""


async def _starts(_session, _context, params) -> None:
    send = _SEND.get()
    if send is None or params.method != "POST" or not params.url.path.endswith("/messages"):
        return
    if send["unclear"]:
        raise SendNotRepeated("the first try may have arrived")
    send["unclear"] = True


async def _ended(_session, _context, params) -> None:
    send = _SEND.get()
    if send is not None and params.response.status == 429:
        send["unclear"] = False


def trace():
    """For `discord.Client(http_trace=…)`; None where aiohttp is missing, as in tests with a stand-in library."""
    try:
        import aiohttp
        config = aiohttp.TraceConfig()
    except (ImportError, AttributeError):
        return None
    config.on_request_start.append(_starts)
    config.on_request_end.append(_ended)
    return config


async def post(target, *args, **kwargs):
    """`target.send(…)`, once."""
    token = _SEND.set({"unclear": False})
    try:
        return await target.send(*args, **kwargs)
    finally:
        _SEND.reset(token)
