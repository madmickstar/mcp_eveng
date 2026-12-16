"""EVENG MCP server: wires the EVENG client into a FastMCP app.

Supports all three transports the `mcp` SDK ships:
  * stdio            -- default, used by local MCP hosts (Claude Desktop, etc.)
  * sse               -- legacy HTTP transport, kept for compatibility
  * streamable-http   -- recommended transport for networked deployments

Which transport to serve is a **CLI flag** (`--sse` / `--http`, no flag =
stdio) handled in `__main__.py` -- it is not read from the environment.
The network-only settings (bind host/port/paths, DNS-rebinding allowlist,
statefulness, log level, optional API key, optional TLS) still come from
`MCPTransportSettings`, read from environment variables / a `.env` file --
see `config.py`.

`--sse`/`--http` are served with our own `uvicorn.Config`, not
`FastMCP.run()`'s -- the SDK's own `run_sse_async`/`run_streamable_http_async`
hardcode a plain-HTTP `uvicorn.Config` with no hook for either an API-key
check or TLS, so this module builds the same Starlette app the SDK would
(via the SDK's own public `sse_app()`/`streamable_http_app()`), optionally
wraps it with `_APIKeyMiddleware`, and serves it with `uvicorn.Config`
ourselves, adding `ssl_certfile`/`ssl_keyfile` when configured.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import sys
import warnings
from typing import Any

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import MCPTransportSettings, Transport, get_mcp_settings
from .dependencies import close_client, get_client
from .tool_config import load_tool_status, make_enabled_predicate
from .tool_logging import ToolCallLoggingFastMCP, build_log_handlers
from .tools import capture, console, folders, labs, meta, networks, nodes, quality, shared_labs, system, users

logger = logging.getLogger("mcp_eveng")

# Hosts the MCP SDK itself treats as loopback and auto-protects against
# DNS-rebinding without any extra configuration.
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

# The `mcp` SDK's internal FastMCP `Settings` model has a `lifespan` field
# typed with a self-referential forward reference to `FastMCP` itself, and
# the SDK never calls `model_rebuild()` on it. pydantic-settings warns about
# this every time a FastMCP instance is constructed, regardless of whether a
# `lifespan` was supplied (nothing reads that field from the environment, so
# the warning has no functional effect) -- it's an upstream SDK quirk, not
# something we can fix from here. Silence just this one message so it
# doesn't clutter stderr on every startup.
warnings.filterwarnings(
    "ignore",
    message=r"Field 'lifespan' has an incomplete definition.*",
)


def _build_transport_security(settings: MCPTransportSettings, transport: Transport) -> TransportSecuritySettings | None:
    """Build the Host-header allowlist that guards the sse/streamable-http listeners.

    stdio never opens a socket, so it needs none of this.

    For a loopback bind host the MCP SDK auto-enables DNS-rebinding
    protection with a loopback-only allowlist, so we leave `transport_security`
    unset and let the SDK's own default handle it. For any other bind host
    (e.g. "0.0.0.0", a LAN IP), the SDK does **not** auto-protect -- without an
    explicit allowlist, requests would be accepted with no Host-header
    validation at all. So MCP_ALLOWED_HOSTS is required in that case.
    """
    if transport == "stdio":
        return None
    if settings.allowed_hosts:
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=settings.allowed_hosts,
        )
    if settings.host in _LOOPBACK_HOSTS:
        return None
    raise RuntimeError(
        f"MCP_HOST={settings.host!r} is not a loopback address, so it needs an "
        "explicit Host-header allowlist. Set MCP_ALLOWED_HOSTS to a comma-separated "
        "list, e.g. MCP_ALLOWED_HOSTS='localhost:*,192.168.10.100:*' -- "
        "otherwise the server would be reachable with no DNS-rebinding protection."
    )


def create_server(settings: MCPTransportSettings | None = None, transport: Transport = "stdio") -> FastMCP:
    """Build a fully-configured `FastMCP` instance with every EVENG tool registered."""
    settings = settings or get_mcp_settings()
    transport_security = _build_transport_security(settings, transport)
    enabled = make_enabled_predicate(load_tool_status(settings.tools_config_path))

    mcp = ToolCallLoggingFastMCP(
        "mcp-eveng",
        instructions=(
            "Tools for automating an EVENG network emulator instance: manage "
            "folders, users, labs, nodes and networks, and start/stop/wipe nodes. "
            "Call get_status first to confirm connectivity. "
            "Labs another user shared with you (PRO) are handled by their own tools: "
            "list_shared_lab, then open_shared_lab with the name exactly as listed, "
            "'<lab name> (<owner username>)'. Then pass the returned lab_path (the owner's "
            "real path, never a /Shared/... path) to every other lab tool."
        ),
        host=settings.host,
        port=settings.port,
        streamable_http_path=settings.http_path,
        sse_path=settings.sse_path,
        # Stateless mode drops streamable-http session persistence so a server
        # restart never leaves a client holding a now-unrecognized session id.
        stateless_http=not settings.stateful,
        transport_security=transport_security,
        # Deliberately no `lifespan=` here. The `mcp` SDK's low-level
        # `Server.run()` enters/exits whatever lifespan it's given once per
        # CONNECTION -- for `--sse`/stateful `--http` that's once per client
        # session (confirmed in `streamable_http_manager.py`'s
        # `_serve_opening_request`), and for stateless `--http` (this
        # project's default) once per individual HTTP request (confirmed in
        # the same module's `_handle_stateless_request`) -- never once for
        # the whole process. `get_client()`'s shared, process-wide
        # `EvengClient` singleton must outlive every individual
        # request/session, so closing it from a lifespan scoped to just one
        # of them would tear it out from under every OTHER one still in
        # flight: a burst of concurrent tool calls would have the first one
        # to finish close the shared HTTP client, and every other call still
        # queued or in progress would then fail with things like "Cannot
        # send a request, as the client has been closed." `run()` below
        # closes it exactly once instead, after the whole server process is
        # done serving requests.
    )

    for module in (system, folders, users, labs, shared_labs, networks, nodes, quality, capture, meta, console):
        module.register(mcp, get_client, enabled)

    return mcp


class _APIKeyMiddleware:
    """Raw ASGI middleware -- rejects any HTTP request that doesn't present
    `Authorization: Bearer <api_key>` with a 401, before it ever reaches the
    real MCP handler. Only installed when `MCP_API_KEY` is set -- see
    `_run_networked`.

    Uses `secrets.compare_digest` for the comparison, not `==` -- a plain
    string comparison short-circuits on the first mismatched byte, which
    leaks (via response timing) how many leading characters of a guessed
    key were correct. That would partially defeat the point of an API key
    check, so this is not a stylistic choice.
    """

    def __init__(self, app: ASGIApp, api_key: str) -> None:
        self._app = app
        self._expected = f"Bearer {api_key}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        presented = headers.get(b"authorization", b"")
        # compare_digest requires equal-length inputs to stay constant-time;
        # a length mismatch is itself a safe, non-sensitive thing to leak
        # (it doesn't narrow down the key's actual content at all).
        if len(presented) != len(self._expected) or not secrets.compare_digest(presented, self._expected):
            response = JSONResponse({"error": "unauthorized"}, status_code=401)
            await response(scope, receive, send)
            return
        await self._app(scope, receive, send)


def _check_tls_files_readable(cert_path: str | None, key_path: str | None) -> None:
    """Raise a clear, actionable error before uvicorn ever gets a chance
    to try. Confirmed live (against the relay's identical check -- see
    `capture_relay/__main__.py`): a bad path (a typo, a missing file,
    wrong permissions) passed to OpenSSL's `load_cert_chain()` surfaces
    as an utterly unhelpful `OSError: [Errno 22] Invalid argument`, with
    nothing indicating which of the two files is the problem or what's
    actually wrong with it -- opening each file ourselves catches the
    same underlying OS errors (missing, wrong type, unreadable) with a
    message that actually says which variable and which path.
    """
    for path, var_name in (
        (cert_path, "MCP_TLS_CERT_PATH"),
        (key_path, "MCP_TLS_KEY_PATH"),
    ):
        if path is None:
            continue
        try:
            with open(path, "rb") as f:
                f.read(1)
        except OSError as e:
            print(f"{var_name} could not be read ({e.strerror or e}): {path!r}", file=sys.stderr)
            raise SystemExit(1) from None


def _is_benign_connection_reset(context: dict[str, Any]) -> bool:
    """True for asyncio's "connection lost" callback failing on an already-reset socket.

    Python's Windows ProactorEventLoop logs `ConnectionResetError: [WinError
    10054]` from `_ProactorBasePipeTransport._call_connection_lost` when a
    client drops a connection abruptly (e.g. an MCP client closing its SSE
    stream). The request has already finished by then, so it is noise, not a
    failure. Matches only that callback with that exception type.
    """
    exc = context.get("exception")
    if not isinstance(exc, ConnectionResetError):
        return False
    where = f"{context.get('message', '')} {context.get('handle', '')}"
    return "_call_connection_lost" in where


def _install_connection_reset_filter(loop: asyncio.AbstractEventLoop) -> None:
    """Demote the benign connection-reset above to DEBUG; every other loop error is unchanged."""

    def handler(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        if _is_benign_connection_reset(context):
            logger.debug("Ignoring client connection reset during close: %s", context.get("exception"))
            return
        loop.default_exception_handler(context)

    loop.set_exception_handler(handler)


def _run_networked(mcp: FastMCP, settings: MCPTransportSettings, transport: Transport) -> None:
    """Serve `--sse`/`--http` ourselves, not via `FastMCP.run()` -- see this
    module's docstring for why."""
    import uvicorn

    app: ASGIApp = mcp.sse_app() if transport == "sse" else mcp.streamable_http_app()

    if settings.api_key is not None:
        app = _APIKeyMiddleware(app, settings.api_key.get_secret_value())
        logger.info("API key required for every request (MCP_API_KEY is set).")
    else:
        logger.info("No API key configured (MCP_API_KEY unset) -- relying on the Host-header allowlist alone.")

    if settings.tls_cert_path and settings.tls_key_path:
        logger.info("Serving over HTTPS (MCP_TLS_CERT_PATH/MCP_TLS_KEY_PATH are set).")
    else:
        logger.info("Serving over plain HTTP (MCP_TLS_CERT_PATH/MCP_TLS_KEY_PATH unset).")

    _check_tls_files_readable(settings.tls_cert_path, settings.tls_key_path)

    config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        ssl_certfile=settings.tls_cert_path,
        ssl_keyfile=settings.tls_key_path,
        ssl_keyfile_password=(settings.tls_key_password.get_secret_value() if settings.tls_key_password else None),
    )
    server = uvicorn.Server(config)

    async def serve() -> None:
        _install_connection_reset_filter(asyncio.get_running_loop())
        try:
            await server.serve()
        finally:
            # Close the shared EVENG client HERE, on the loop that opened its
            # keep-alive (TLS) connections. Closing it after `anyio.run()` has
            # returned means a brand-new loop tries to close sockets owned by
            # the old, already-closed one, which raises "Event loop is closed"
            # on Windows/Python 3.13 (seen on Ctrl+C). Shielded so a Ctrl+C
            # cancellation can't interrupt the close.
            with anyio.CancelScope(shield=True):
                await _close_client_quietly()

    anyio.run(serve)


async def _close_client_quietly() -> None:
    """Close the shared client; shutdown must never fail because a socket won't close cleanly."""
    try:
        await close_client()
    except Exception:  # noqa: BLE001 -- best effort at process exit
        logger.debug("Ignoring error while closing the EVENG client at shutdown.", exc_info=True)


def run(transport: Transport = "stdio") -> None:
    """Entrypoint used by both `python -m mcp_eveng` and the `mcp-eveng` console script."""
    settings = get_mcp_settings()
    # stdout is reserved for the stdio JSON-RPC stream -- logs always go to
    # stderr, regardless of transport, so they never corrupt the protocol.
    # A rotating log file under MCP_LOG_DIR is an additional destination,
    # only added when MCP_LOG_FILE_ENABLED is true -- see tool_logging.py.
    handlers = build_log_handlers(
        file_enabled=settings.log_file_enabled,
        log_dir=settings.log_dir,
        max_mb=settings.log_max_mb,
        backup_count=settings.log_backup_count,
        stderr_stream=sys.stderr,
    )
    logging.basicConfig(level=settings.log_level, handlers=handlers)
    mcp = create_server(settings, transport)
    logger.info("Starting mcp-eveng with transport=%s", transport)
    if settings.log_file_enabled:
        logger.info(
            "Also writing logs to %s/%s (rolling every %.1fMB, keeping %d backup file(s)).",
            settings.log_dir,
            "mcp-eveng.log",
            settings.log_max_mb,
            settings.log_backup_count,
        )
    try:
        if transport == "stdio":
            mcp.run(transport="stdio")
        else:
            _run_networked(mcp, settings, transport)
    except KeyboardInterrupt:
        # Ctrl+C is a normal way to stop the server, especially in --sse/--http
        # mode running in a foreground terminal. Exit quietly with a friendly
        # message instead of letting the KeyboardInterrupt traceback spill out.
        # Printed to stderr, never stdout -- stdout carries the stdio
        # JSON-RPC stream, and a stray line there could confuse a host that's
        # still reading it during shutdown.
        print("\nGoodbye!", file=sys.stderr)
        raise SystemExit(0) from None
    finally:
        # Close the shared EVENG HTTP client here, exactly once, at genuine
        # whole-process shutdown -- deliberately NOT via FastMCP's
        # `lifespan=` parameter; see the comment on `ToolCallLoggingFastMCP(...)`
        # in `create_server()` above for why that would be actively harmful
        # (it's scoped per connection/session/request, not per process).
        # Already closed on the server's own loop for --sse/--http (making
        # this a no-op); stdio's loop lives inside FastMCP, so this is its
        # only chance. Never raises: a leftover socket tied to a dead loop
        # must not turn a clean Ctrl+C into a traceback.
        anyio.run(_close_client_quietly)
