"""Official MCP Python SDK adapter.

No module outside ``agent_core.adapters.mcp`` imports an MCP SDK type.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import shlex
import threading
from collections.abc import AsyncIterator, Coroutine
from contextlib import AsyncExitStack, asynccontextmanager
from copy import deepcopy
from types import TracebackType
from typing import Any, NamedTuple, Self
from urllib.parse import urlsplit

import anyio
import httpx2
from mcp import Client, StdioServerParameters
from mcp.client import Transport
from mcp.client import stdio as mcp_stdio
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED, Prompt, Resource

from agent_core.domain.credentials import SecretValue
from agent_core.domain.errors import MCPTransportError, MCPUnauthorizedError
from agent_core.domain.mcp import (
    MCPAuthScheme,
    MCPCallResult,
    MCPDiscovery,
    MCPRemotePrompt,
    MCPRemoteResource,
    MCPRemoteTool,
    MCPServerConfig,
    MCPTransport,
)

_STDIO_SPAWN_LOCK = threading.Lock()
type _ExitArguments = tuple[type[BaseException] | None, BaseException | None, TracebackType | None]


class _OwnerExit(NamedTuple):
    failure: BaseException | None
    http_read_error_on_unwind: bool
    only_http_read_errors: bool


def _exact_environment_stdio_client(parameters: StdioServerParameters) -> Transport:
    """Spawn with exactly the constructed environment despite SDK inheritance.

    MCP SDK 2 merges a fixed process-derived environment before applying
    ``StdioServerParameters.env``. Every platform MCP SDK import is confined to
    this package, so a process-wide lock can cover every stdio spawn while the
    adapter suppresses that SDK default for the spawn window.
    """

    @asynccontextmanager
    async def exact_transport() -> AsyncIterator[Any]:
        transport = mcp_stdio.stdio_client(parameters)
        await anyio.to_thread.run_sync(_STDIO_SPAWN_LOCK.acquire, abandon_on_cancel=False)
        try:
            inherited = mcp_stdio.DEFAULT_INHERITED_ENV_VARS
            mcp_stdio.DEFAULT_INHERITED_ENV_VARS = []
            try:
                streams = await transport.__aenter__()
            finally:
                mcp_stdio.DEFAULT_INHERITED_ENV_VARS = inherited
        finally:
            _STDIO_SPAWN_LOCK.release()
        try:
            yield streams
        finally:
            await transport.__aexit__(None, None, None)

    return exact_transport()


def _unauthorized(exc: BaseException) -> bool:
    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if getattr(current, "status_code", None) == 401:
            return True
        if str(current).strip().endswith("gmail.credential_rejected"):
            # A first-party stdio server validates its refresh grant during
            # MCP initialization. This content-free code is the only signal
            # available across that process boundary.
            return True
        response = getattr(current, "response", None)
        if getattr(response, "status_code", None) == 401:
            return True
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        pending.extend(
            item for item in (current.__cause__, current.__context__) if item is not None
        )
    return False


def _text_content(value: object) -> tuple[str, ...]:
    content = getattr(value, "content", None)
    if content is None:
        content = getattr(value, "contents", ())
    if not isinstance(content, (list, tuple)):
        content = (content,)
    result: list[str] = []
    for item in content:
        text = getattr(item, "text", None)
        if isinstance(text, str):
            result.append(text)
            continue
        resource = getattr(item, "resource", None)
        resource_text = getattr(resource, "text", None)
        if isinstance(resource_text, str):
            result.append(resource_text)
            continue
        dumper = getattr(item, "model_dump_json", None)
        result.append(dumper() if callable(dumper) else str(item))
    return tuple(result)


class SDKMCPClient:
    def __init__(
        self,
        config: MCPServerConfig,
        credential: SecretValue | None,
        environment: dict[str, str],
        *,
        http_proxy_url: str | None = None,
    ) -> None:
        """Keep connection settings and lifecycle coordination private to this client."""
        self._config = config
        self._credential = credential
        self._environment = dict(environment)
        self._http_proxy_url = http_proxy_url
        self._stack: AsyncExitStack | None = None
        self._client: Client | None = None
        self._owner: asyncio.Task[_OwnerExit] | None = None
        self._ready: asyncio.Future[None] | None = None
        self._shutdown: asyncio.Future[_ExitArguments] | None = None
        self._reported_disconnect: asyncio.Future[_ExitArguments] | None = None
        self._abort_scope: anyio.CancelScope | None = None
        self._force_close_requested = False

    async def __aenter__(self) -> Self:
        """Wait for the owner task to establish a usable SDK connection."""
        await self._connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._close(exc_type, exc, traceback)

    async def force_close(self) -> None:
        """Interrupt the owner while respecting the SDK's shielded transport teardown."""
        owner = self._owner
        if owner is None:
            return
        self._force_close_requested = True
        if self._abort_scope is not None:
            self._abort_scope.cancel()
        try:
            failure = (await asyncio.shield(owner)).failure
        except asyncio.CancelledError as exc:
            caller = asyncio.current_task()
            if not owner.cancelled() or (caller is not None and caller.cancelling()):
                raise
            failure = exc
        if self._owner is owner:
            self._owner = None
            self._ready = None
            self._shutdown = None
        if failure is not None and not isinstance(failure, asyncio.CancelledError):
            if isinstance(failure, (MCPUnauthorizedError, MCPTransportError)):
                raise failure
            raise MCPTransportError from failure

    async def _headers(self) -> dict[str, str]:
        if self._config.auth_scheme is MCPAuthScheme.NONE:
            return {}
        if self._credential is None:
            raise MCPUnauthorizedError
        endpoint = urlsplit(self._config.endpoint)
        if endpoint.scheme != "https" or endpoint.hostname is None:
            raise MCPTransportError
        if self._config.auth_scheme in {MCPAuthScheme.BEARER, MCPAuthScheme.OAUTH2_AUTHORIZATION}:
            # A sign-in's access token arrives resolved and refreshed (ADR-0255).
            return {"Authorization": f"Bearer {self._credential.reveal()}"}
        if self._config.auth_scheme is MCPAuthScheme.HEADER:
            if self._config.auth_name is None:
                raise MCPUnauthorizedError
            return {self._config.auth_name: self._credential.reveal()}
        if self._config.auth_scheme is MCPAuthScheme.OAUTH2_CLIENT:
            return {"Authorization": f"Bearer {await self._exchange_client_token()}"}
        return {}

    async def _exchange_client_token(self) -> str:
        """Exchange client credentials over HTTPS with normalized authentication failures."""
        if self._credential is None or self._config.token_endpoint is None:
            raise MCPUnauthorizedError
        token_endpoint = urlsplit(self._config.token_endpoint)
        if token_endpoint.scheme != "https" or token_endpoint.hostname is None:
            raise MCPTransportError
        try:
            parsed = json.loads(self._credential.reveal())
            if not isinstance(parsed, dict):
                raise ValueError
            client_id = parsed["client_id"]
            client_secret = parsed["client_secret"]
            if not isinstance(client_id, str) or not isinstance(client_secret, str):
                raise ValueError
        except (KeyError, ValueError, json.JSONDecodeError) as exc:
            raise MCPUnauthorizedError from exc
        try:
            async with httpx2.AsyncClient(
                proxy=self._http_proxy_url,
                follow_redirects=False,
            ) as client:
                response = await client.post(
                    self._config.token_endpoint,
                    data={
                        "grant_type": "client_credentials",
                        "scope": " ".join(self._config.token_scopes),
                    },
                    auth=(client_id, client_secret),
                )
                if response.status_code == 401:
                    raise MCPUnauthorizedError
                response.raise_for_status()
                payload = response.json()
        except MCPUnauthorizedError:
            raise
        except Exception as exc:
            raise MCPTransportError from exc
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not token:
            raise MCPUnauthorizedError
        return token

    async def _connect(self) -> None:
        """Keep transport and SDK cancellation scopes in a persistent owner task."""
        if self._owner is not None:
            raise RuntimeError("MCP client is already connected or closing")
        self._force_close_requested = False
        self._reported_disconnect = None
        loop = asyncio.get_running_loop()
        ready: asyncio.Future[None] = loop.create_future()
        shutdown: asyncio.Future[_ExitArguments] = loop.create_future()
        self._ready = ready
        self._shutdown = shutdown
        owner = asyncio.create_task(self._connection_lifetime(ready, shutdown))
        self._owner = owner

        def complete_cancelled_startup(_owner: asyncio.Task[_OwnerExit]) -> None:
            """Wake startup even if shutdown cancelled its owner before its first step."""
            if not ready.done():
                ready.set_exception(MCPTransportError())
                ready.exception()

        owner.add_done_callback(complete_cancelled_startup)
        try:
            await asyncio.shield(ready)
        except BaseException:
            self._request_close((None, None, None))
            # The runtime gives cleanup its own bounded wait. In particular, a
            # startup timeout must propagate while the owner is still unwinding.
            if owner.done() and self._owner is owner:
                self._owner = None
                self._ready = None
                self._shutdown = None
            raise

    async def _connection_lifetime(
        self,
        ready: asyncio.Future[None],
        shutdown: asyncio.Future[_ExitArguments],
    ) -> _OwnerExit:
        """Enter and unwind every SDK context in this task, isolating its failures."""
        failure: BaseException | None = None
        http_read_error_on_unwind = only_http_read_errors = False
        exit_arguments: _ExitArguments = (None, None, None)
        try:
            # This scope precedes every SDK scope and exits after all of them. Its
            # cancellation respects the SDK's shielded subprocess flush/kill/reap;
            # native owner.cancel() during teardown would bypass those shields.
            with anyio.CancelScope() as abort_scope:
                self._abort_scope = abort_scope
                try:
                    if self._force_close_requested:
                        raise asyncio.CancelledError
                    await self._open_owned()
                    ready.set_result(None)
                    exit_arguments = await shutdown
                except BaseException as exc:
                    failure = exc
                finally:
                    if not ready.done():
                        ready.set_exception(
                            failure
                            if isinstance(failure, (MCPUnauthorizedError, MCPTransportError))
                            else MCPTransportError()
                        )
                        # A cancelled startup caller may no longer await this future.
                        ready.exception()
                    try:
                        await self._close_owned(*exit_arguments)
                    except BaseException as exc:
                        if failure is None:
                            failure = exc
                        elif isinstance(failure, asyncio.CancelledError) and isinstance(
                            exc, BaseExceptionGroup
                        ):
                            # The task group reports its child failure when its context exits.
                            reads, other = exc.split(httpx2.ReadError)
                            http_read_error_on_unwind = reads is not None
                            only_http_read_errors = other is None
        finally:
            self._abort_scope = None
        return _OwnerExit(failure, http_read_error_on_unwind, only_http_read_errors)

    def _request_close(self, arguments: _ExitArguments) -> None:
        """Request shutdown without cancelling callers or an active SDK cleanup."""
        shutdown, owner, ready = self._shutdown, self._owner, self._ready
        if shutdown is None or owner is None:
            return
        if not shutdown.done():
            shutdown.set_result(arguments)
        if ready is not None and not ready.done() and not owner.cancelling():
            owner.cancel()

    async def _open_owned(self) -> None:
        """Construct SDK contexts only from the connection's lifetime task."""
        stack = AsyncExitStack()
        try:
            if self._config.transport is MCPTransport.STDIO:
                command = shlex.split(self._config.endpoint)
                if not command:
                    raise ValueError("MCP stdio command is empty")
                transport = _exact_environment_stdio_client(
                    StdioServerParameters(
                        command=command[0],
                        args=command[1:],
                        env=dict(self._environment),
                    )
                )
            else:
                http_client = await stack.enter_async_context(
                    httpx2.AsyncClient(
                        headers=await self._headers(),
                        # The HTTP default otherwise cuts discovery off after five
                        # seconds, before the bounded MCP response window.
                        timeout=httpx2.Timeout(5.0, read=float(self._config.timeout_seconds)),
                        proxy=self._http_proxy_url,
                        follow_redirects=False,
                    )
                )
                transport = streamable_http_client(
                    self._config.endpoint,
                    http_client=http_client,
                )
            client = Client(
                transport,
                read_timeout_seconds=float(self._config.timeout_seconds),
                sampling_callback=None,
                list_roots_callback=None,
                elicitation_callback=None,
            )
            self._client = await stack.enter_async_context(client)
            self._stack = stack.pop_all()
        except BaseException as exc:
            await stack.aclose()
            if _unauthorized(exc):
                raise MCPUnauthorizedError from exc
            if isinstance(exc, (MCPUnauthorizedError, MCPTransportError)):
                raise
            if not isinstance(exc, Exception):
                raise
            raise MCPTransportError from exc

    async def _close(
        self,
        exc_type: type[BaseException] | None = None,
        exc: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        """Ask the owner to close; caller cancellation never interrupts teardown."""
        owner = self._owner
        if owner is None:
            return
        shutdown = self._shutdown
        self._request_close((exc_type, exc, traceback))
        http_read_error_on_unwind = False
        try:
            failure, http_read_error_on_unwind, only_reads = await asyncio.shield(owner)
            if (
                only_reads
                and shutdown is not None
                and self._reported_disconnect is shutdown
                and not self._force_close_requested
                and exc_type is None
            ):
                # The operation already raised for this disconnect; unwind found no other error.
                failure = None
        except asyncio.CancelledError as exc:
            caller = asyncio.current_task()
            if not owner.cancelled() or (caller is not None and caller.cancelling()):
                raise
            # An owner cancelled before its first step has no SDK scopes to
            # unwind and must not cancel an unrelated close caller.
            failure = exc
        if self._owner is owner:
            self._owner = None
            self._ready = None
            self._shutdown = None
        if failure is not None:
            if isinstance(failure, (MCPUnauthorizedError, MCPTransportError)):
                raise failure
            raise MCPTransportError(
                http_read_error_on_unwind=http_read_error_on_unwind
            ) from failure

    async def _close_owned(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Unwind in the same task that entered the SDK and transport contexts."""
        stack, self._stack = self._stack, None
        self._client = None
        if stack is not None:
            await stack.__aexit__(exc_type, exc, traceback)

    def _connected(self) -> Client:
        if self._client is None:
            raise MCPTransportError
        return self._client

    def _lost_http_connection(
        self, exc: Exception, shutdown: asyncio.Future[_ExitArguments] | None
    ) -> bool:
        # A child transport failure cancels the owner's shutdown wait and the SDK wakes
        # pending requests with CONNECTION_CLOSED. Neither signal by itself is enough.
        return (
            isinstance(exc, MCPError)
            and exc.code == CONNECTION_CLOSED
            and self._config.transport is MCPTransport.HTTP
            and shutdown is not None
            and shutdown is self._shutdown
            and shutdown.cancelled()
        )

    def _request_failure(
        self, exc: Exception, shutdown: asyncio.Future[_ExitArguments] | None
    ) -> MCPTransportError:
        if self._lost_http_connection(exc, shutdown):
            self._reported_disconnect = shutdown
        return MCPTransportError()

    async def discover(self) -> MCPDiscovery:
        """Discover tools and render only prompts whose required arguments are available."""
        shutdown = self._shutdown
        try:
            client = self._connected()
            listed_tools = await client.list_tools()
            capabilities = client.server_capabilities
            prompt_declarations: list[Prompt] = []
            if capabilities.prompts is not None:
                prompt_declarations = (await client.list_prompts()).prompts
            resource_declarations: list[Resource] = []
            if capabilities.resources is not None:
                resource_declarations = (await client.list_resources()).resources
            prompts: list[MCPRemotePrompt] = []
            for prompt in prompt_declarations:
                # Discovery has no caller-supplied inputs for parameterized prompts.
                if any(argument.required for argument in prompt.arguments or ()):
                    continue
                try:
                    rendered = await client.get_prompt(prompt.name, {})
                except MCPError as exc:
                    if _unauthorized(exc):
                        raise MCPUnauthorizedError from exc
                    if self._lost_http_connection(exc, shutdown):
                        raise
                    continue
                body = "\n".join(
                    text for message in rendered.messages for text in _text_content(message)
                )
                if body:
                    prompts.append(
                        MCPRemotePrompt(
                            name=prompt.name,
                            description=prompt.description or "",
                            body=body,
                        )
                    )
            return MCPDiscovery(
                tools=tuple(
                    MCPRemoteTool(
                        name=tool.name,
                        description=tool.description or "",
                        input_schema=dict(tool.input_schema),
                        application_only=(tool.meta or {}).get("veetbot/application-only") is True,
                    )
                    for tool in listed_tools.tools
                ),
                prompts=tuple(prompts),
                resources=tuple(
                    MCPRemoteResource(
                        uri=str(resource.uri),
                        name=resource.name,
                        description=resource.description or "",
                    )
                    for resource in resource_declarations
                ),
            )
        except Exception as exc:
            if _unauthorized(exc):
                raise MCPUnauthorizedError from exc
            if isinstance(exc, (MCPUnauthorizedError, MCPTransportError)):
                raise
            raise self._request_failure(exc, shutdown) from exc

    def call_tool(self, name: str, arguments: dict[str, Any]) -> Coroutine[Any, Any, MCPCallResult]:
        """Accept the exact connection and payload now. Defer all I/O until awaited."""
        return self._send_tool(self._connected(), self._shutdown, name, deepcopy(arguments))

    async def _send_tool(
        self,
        client: Client,
        shutdown: asyncio.Future[_ExitArguments] | None,
        name: str,
        arguments: dict[str, Any],
    ) -> MCPCallResult:
        if client is not self._client or shutdown is not self._shutdown:
            raise MCPTransportError
        try:
            result = await client.call_tool(name, arguments)
            structured = getattr(result, "structured_content", None)
            return MCPCallResult(
                content=_text_content(result),
                structured=structured if isinstance(structured, dict) else None,
                is_error=bool(getattr(result, "is_error", False)),
            )
        except Exception as exc:
            if _unauthorized(exc):
                raise MCPUnauthorizedError from exc
            if isinstance(exc, MCPUnauthorizedError):
                raise
            raise self._request_failure(exc, shutdown) from exc

    async def read_resource(self, uri: str | None) -> MCPCallResult:
        shutdown = self._shutdown
        try:
            if uri is None:
                resources = await self._connected().list_resources()
                return MCPCallResult(
                    content=tuple(str(resource.uri) for resource in resources.resources),
                    structured={
                        "resources": [str(resource.uri) for resource in resources.resources]
                    },
                )
            result = await self._connected().read_resource(uri)
            return MCPCallResult(content=_text_content(result))
        except Exception as exc:
            if _unauthorized(exc):
                raise MCPUnauthorizedError from exc
            if isinstance(exc, MCPUnauthorizedError):
                raise
            raise self._request_failure(exc, shutdown) from exc

    async def reauthenticate(
        self,
        credential: SecretValue | None,
        environment: dict[str, str],
    ) -> bool:
        previous = None if self._credential is None else self._credential.reveal().encode()
        replacement = None if credential is None else credential.reveal().encode()
        if previous is None or replacement is None:
            changed = previous != replacement
        else:
            changed = not hmac.compare_digest(previous, replacement)
        if self._config.auth_scheme is MCPAuthScheme.OAUTH2_CLIENT and replacement is not None:
            changed = True
        if not changed:
            return False
        await self._close()
        self._credential = credential
        self._environment = dict(environment)
        await self._connect()
        return True


class SDKMCPClientFactory:
    def __init__(
        self, *, http_proxy_url: str | None = None, owner_proxy_url: str | None = None
    ) -> None:
        self._http_proxy_url = http_proxy_url
        self._owner_proxy_url = owner_proxy_url

    def __call__(
        self,
        config: MCPServerConfig,
        credential: SecretValue | None,
        environment: dict[str, str],
    ) -> SDKMCPClient:
        # Owner-added servers use the owner MCP transport, every other HTTP row
        # the sandbox allowlist's (ADR-0255 decision 7).
        proxy_url = self._owner_proxy_url if config.owner_managed else self._http_proxy_url
        if config.transport is MCPTransport.HTTP and proxy_url is None:
            raise MCPTransportError
        return SDKMCPClient(
            config,
            credential,
            environment,
            http_proxy_url=proxy_url,
        )
