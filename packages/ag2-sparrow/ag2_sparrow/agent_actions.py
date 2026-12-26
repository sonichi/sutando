"""S.space Actions called as this agent, with the relay token its Sparrow already holds.

The token is exchanged for a short-lived access token (mcp_auth's discovery and mint, which send it to the
relay's own origin only), then each call is one `tools/call` on the endpoint the relay names. Nothing is
kept on disk and no value of either token reaches an error text."""
from __future__ import annotations

import email.utils
import http.client
import json
import urllib.error
import urllib.request
from typing import Optional

from . import gateway_instance, mcp_auth

PROTOCOL_VERSION = "2025-06-18"
REPLY_MAX = 1024 * 1024
TIMEOUT_S = 3.0
# The Action needs the tool the host confirms, not the safe one.
REQUIRES_EXECUTE = "ACTION_REQUIRES_EXECUTE"
# The server keeps the call and runs it itself once a person approved it there. `details`: its approval.
HELD = "approval_required"
# The server does not take this agent's sign-in; only a new one changes that.
NO_SIGN_IN = "no_sign_in"
SIGN_IN_REFUSED = ("http_401", "http_403", "UNAUTHORIZED", NO_SIGN_IN)
# The only answers that say the server looked at the call and turned it down. Any other error, a status with no
# answer included, may follow a call that was carried out.
REFUSALS = ("INVALID_INPUT", "UNAUTHORIZED", "FORBIDDEN", "NOT_FOUND")


class ActionError(Exception):
    """A call that gave no result. `transient`: unless the server refused it, it may have been carried out, or work
    later. `code`: the server's word; `details`: what it gave with it.
    `sent`: False when the sign-in failed, so the call itself was never made. `kind`: the server's general word, where
    `code` is a more specific one."""

    def __init__(self, message: str, *, code: str = "", transient: bool = False, details: "Optional[dict]" = None,
                 sent: bool = True, kind: str = ""):
        super().__init__(message)
        self.kind = kind or code
        self.code, self.transient, self.details, self.sent = code, transient, details or {}, sent


def _answer(result: dict) -> dict:
    """A tool result's JSON: its structuredContent, else the last text content that is an object."""
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    for item in reversed(result.get("content") or []):
        try:
            value = json.loads(item.get("text") or "")
        except (AttributeError, TypeError, ValueError):
            continue
        if isinstance(value, dict):
            return value
    return {}


def _code(env: dict) -> str:
    """The most specific word an error answer gives, wherever that server puts it."""
    for source in (env.get("details"), env.get("error"), env):
        if isinstance(source, dict):
            for key in ("error_code", "code"):
                if isinstance(source.get(key), str) and source[key]:
                    return source[key]
    return ""


def _details(env: dict) -> dict:
    """What an error answer says beside its code, wherever that server puts it."""
    for source in (env, env.get("error")):
        if isinstance(source, dict) and isinstance(source.get("details"), dict):
            return source["details"]
    return {}


def _kind(env: dict) -> str:
    return next((s["code"] for s in (env, env.get("error")) if isinstance(s, dict) and isinstance(s.get("code"), str)), "")


def _refused(env: dict) -> bool:
    return any(isinstance(source, dict) and source.get("code") in REFUSALS for source in (env, env.get("error")))


def _stamp(headers) -> "Optional[float]":
    """The server's own time in an answer's Date header."""
    try:
        return email.utils.parsedate_to_datetime(headers["Date"]).timestamp()
    except (TypeError, ValueError, AttributeError, KeyError):
        return None


class Client:
    def __init__(self, relay_url: str, secret: str, timeout: float = TIMEOUT_S):
        self._relay, self._secret, self._timeout = relay_url, secret, timeout
        self._url = self._access = ""
        self.server_time: "Optional[float]" = None      # as the last answer of the endpoint is stamped

    def _connect(self) -> None:
        try:
            mint_url, self._url = mcp_auth.discover(self._relay, self._secret, self._timeout)
            self._access = mcp_auth.mint(mint_url, self._secret, self._timeout)
        except mcp_auth.McpAuthError as e:
            raise ActionError(str(e), code=f"http_{e.status}" if e.status in (401, 403) else "sign_in",
                              transient=True, sent=False) from None

    def _post(self, name: str, arguments: dict) -> dict:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": name, "arguments": arguments}}).encode()
        status = 0
        try:
            with gateway_instance.gateway_call(self._relay):
                req = urllib.request.Request(self._url, data=body, method="POST", headers={
                    "Authorization": f"Bearer {self._access}", "Content-Type": "application/json",
                    "Accept": "application/json", "MCP-Protocol-Version": PROTOCOL_VERSION,
                    "User-Agent": mcp_auth.USER_AGENT})
                try:
                    with urllib.request.build_opener(mcp_auth._NoRedirect).open(req, timeout=self._timeout) as resp:
                        self.server_time = _stamp(resp.headers)
                        reply = json.loads(resp.read(REPLY_MAX))
                except urllib.error.HTTPError as e:
                    self.server_time = _stamp(e.headers)
                    e.close()
                    status, reply = e.code, None
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
            raise ActionError(f"{name} got no answer ({type(e).__name__})", transient=True) from None
        if reply is None:
            raise ActionError(f"{name} answered http {status}", code=f"http_{status}", transient=True)
        result = reply.get("result") if isinstance(reply, dict) else None
        if not isinstance(result, dict):
            raise ActionError(f"{name} answered without a result", transient=True)
        env = _answer(result)
        if result.get("isError"):
            code = _code(env)
            raise ActionError(f"{name} was refused ({code or 'no reason given'})", code=code,
                              transient=not _refused(env), details=_details(env), kind=_kind(env))
        return env

    def tool(self, name: str, arguments: dict) -> dict:
        """One tool's answer; ActionError when there is none."""
        if not self._access:
            self._connect()
        return self._post(name, arguments)

    def execute(self, action: str, arguments: dict, room_id: str, operation_id: str,
                turn: "Optional[dict]" = None) -> dict:
        """The Action's result, through the safe tool, else the confirmed one when it asks for that. `turn`: the
        task_id and execution_generation it is made for, by which the server knows who asked."""
        call = {"action": action, "arguments": arguments, "room_id": room_id, "operation_id": operation_id,
                **(turn or {})}
        try:
            env = self.tool("room.action.execute_safe", call)
        except ActionError as e:
            if e.code != REQUIRES_EXECUTE:
                raise
            env = self.tool("room.action.execute", call)
        return self._result(action, env)

    def read(self, action: str, arguments: dict, room_id: str) -> dict:
        return self._result(action, self.tool("room.action.read",
                                              {"action": action, "arguments": arguments, "room_id": room_id}))

    @staticmethod
    def _result(action: str, env: dict) -> dict:
        if env.get("status") == HELD and isinstance(env.get("approval"), dict):
            raise ActionError(f"{action} waits for the platform's approval", code=HELD, transient=True, details=env["approval"])
        if not isinstance(env.get("result"), dict):
            raise ActionError(f"{action} gave no result", code=_code(env), transient=True)
        return env["result"]


def for_environ(env, timeout: float = TIMEOUT_S) -> "Optional[Client]":
    """A client for the relay credential a Sparrow given `env` would use; None when there is none."""
    from .gateway_credential_io import relay_credential
    url, secret = relay_credential(env)
    return Client(url, secret, timeout) if url and secret else None
