"""The seam to an MCP server. The bridge talks to a :class:`McpTransport`; :class:`ContextRuntimeTransport` is the production one and
reuses Context Runtime's MCP client (stdio or HTTP) rather than carrying a second client.

What the bridge needs from a transport, beyond calling a tool, is to be told whether a failed call was ever SENT: ``McpCallError.sent``
is ``False`` only when the request provably never left; ``True`` or ``None`` mean the outcome is unknown.
"""
from __future__ import annotations

import inspect
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence


class McpCallError(Exception):
    """A tool call that did not return a result. ``sent``: False = never written (nothing happened); True = written, no answer; None = cannot tell.
    ``rejected``: the server answered that the REQUEST was invalid (it did not run the tool). ``timed_out`` and ``oversize`` say why."""

    def __init__(self, message: str, *, sent: Optional[bool], rejected: bool = False, timed_out: bool = False, oversize: bool = False) -> None:
        super().__init__(message)
        self.sent, self.rejected, self.timed_out, self.oversize = sent, rejected, timed_out, oversize

    @property
    def never_ran(self) -> bool:
        return self.sent is False or self.rejected


class TransportUnavailable(RuntimeError):
    """The installed MCP client lacks what governed execution needs (timeouts and typed failures)."""


@dataclass(frozen=True)
class Discovery:
    """What a server announced. All of it is the server's claim: untrusted data."""
    server_info: Mapping[str, Any] = field(default_factory=dict)
    tools: Sequence[Mapping[str, Any]] = ()


class McpTransport(Protocol):
    def discover(self) -> Discovery: ...
    def call_tool(self, name: str, arguments: Mapping[str, Any], *, timeout: Optional[float] = None) -> Mapping[str, Any]: ...
    def close(self) -> None: ...


class ContextRuntimeTransport:
    """Wraps ``context_runtime.tools.mcp.MCPClient``. ``factory`` builds a client; after a timeout or a lost connection the client is
    dropped (a late answer could otherwise be read as the answer to the next call) and the next use builds a new one."""

    def __init__(self, factory: Callable[[], Any], *, timeout: Optional[float] = None) -> None:
        self._factory = factory
        self._timeout = timeout
        self._client: Any = None
        self._lock = threading.RLock()

    @classmethod
    def stdio(cls, command: Sequence[str], env: Optional[Mapping[str, str]] = None, *, timeout: Optional[float] = 30.0,
              max_response_bytes: Optional[int] = 1_000_000) -> "ContextRuntimeTransport":
        def make():
            from context_runtime.tools.mcp import MCPClient  # noqa: PLC0415 - optional dependency
            try:
                return MCPClient.stdio(list(command), dict(env or {}), timeout=timeout, max_response_bytes=max_response_bytes)
            except TypeError as e:
                raise TransportUnavailable("governed MCP needs a context-runtime whose MCPClient takes timeout= and max_response_bytes=") from e
        return cls(make, timeout=timeout)

    @classmethod
    def http(cls, url: str, headers: Optional[Mapping[str, str]] = None, *, timeout: Optional[float] = 30.0,
             max_response_bytes: Optional[int] = 1_000_000) -> "ContextRuntimeTransport":
        def make():
            from context_runtime.tools.mcp import MCPClient  # noqa: PLC0415
            try:
                return MCPClient.http(url, dict(headers or {}), timeout=timeout, max_response_bytes=max_response_bytes)
            except TypeError as e:
                raise TransportUnavailable("governed MCP needs a context-runtime whose MCPClient takes timeout= and max_response_bytes=") from e
        return cls(make, timeout=timeout)

    def _get(self):
        if self._client is None:
            self._client = self._factory()
        return self._client

    def _drop(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _classify(exc: BaseException) -> McpCallError:
        sent = getattr(exc, "sent", None)               # MCPTransportError.sent; an untyped RuntimeError (older client) is "cannot tell"
        if getattr(exc, "request_rejected", False):
            return McpCallError("the server rejected the request", sent=True, rejected=True)
        return McpCallError(type(exc).__name__, sent=sent, timed_out=bool(getattr(exc, "timed_out", False)),
                            oversize=bool(getattr(exc, "oversize", False)))

    def discover(self) -> Discovery:
        with self._lock:
            try:
                client = self._get()
                if hasattr(client, "discover"):
                    d = client.discover()
                    return Discovery(dict(d.server_info), tuple(t.raw if getattr(t, "raw", None) else {"name": t.name} for t in d.tools))
                return Discovery({}, tuple(client.list_tools()))
            except TransportUnavailable:
                raise
            except Exception as e:  # noqa: BLE001
                self._drop()
                raise self._classify(e) from None

    def call_tool(self, name: str, arguments: Mapping[str, Any], *, timeout: Optional[float] = None) -> Mapping[str, Any]:
        with self._lock:
            try:
                client = self._get()
            except TransportUnavailable:
                raise
            except Exception:  # noqa: BLE001 - the server could not even be started: nothing was sent
                raise McpCallError("the server could not be reached", sent=False) from None
            try:
                # decided BEFORE the call: a TypeError raised after the request was written must never lead to a second send
                if "timeout" in inspect.signature(client.call_tool).parameters:
                    return client.call_tool(name, dict(arguments), timeout=timeout if timeout is not None else self._timeout)
                return client.call_tool(name, dict(arguments))
            except Exception as e:  # noqa: BLE001
                err = self._classify(e)
                if err.sent is not False or err.timed_out or err.oversize:
                    self._drop()
                raise err from None

    def close(self) -> None:
        with self._lock:
            self._drop()
