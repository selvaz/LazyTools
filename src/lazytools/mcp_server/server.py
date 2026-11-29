"""Core of the LazyTools MCP *server*.

This is the mirror of :mod:`lazytools.connectors.mcp` (the MCP *client*):
instead of consuming an external MCP server, it **exposes** LazyTools'
own tool providers over the Model Context Protocol so that any MCP host
(Claude Desktop, Claude Code, Codex, …) can call ``datahub_*``,
``statistical_*``, ``regime_*`` and friends as native tools.

The bridge is thin because LazyBridge already normalises everything behind
a single :class:`lazybridge.Tool` abstraction:

* ``tool.definition()`` yields a JSON-Schema ``ToolDefinition`` — exactly
  what MCP's ``Tool.inputSchema`` wants;
* ``await tool.run(**kwargs)`` dispatches with argument validation built in.

So the whole server is: expand providers → list them → dispatch calls.

The ``mcp`` SDK is imported lazily (mirroring the client connector) so this
module imports fine without the ``[mcp]`` extra; only :func:`build_server`
and :func:`serve_stdio` require it.

Safety
------
The server is **read-only by default**. ``read_only=True`` (the default)
drops any tool whose name matches :data:`UNSAFE_TOOL_PATTERNS` as a
belt-and-suspenders guard on top of the provider-level gating (e.g.
``DataHubTools()`` already omits the refresh writers, ``RegimeTools()``
already omits the fit/persist/delete writers). Pass ``read_only=False``
only when you have deliberately wired confirmation/allow-list gating
around the mutating tools yourself.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import sys
from collections.abc import Iterable, Sequence
from numbers import Integral, Real
from typing import TYPE_CHECKING, Any, cast

from lazybridge import Tool
from lazybridge.policy import PolicyDenied, PolicyError, current_policy_context

from lazytools.connectors.code_support._policy import CODE_ACCESS, authorize, local_launch, task_scope
from lazytools.mcp_server import _approval_notifications
from lazytools.mcp_server._code_scope import CodeTaskResolver

if TYPE_CHECKING:  # pragma: no cover - typing only
    from mcp.server.lowlevel import Server

logger = logging.getLogger("lazytools.mcp_server")

_NATIVE_CODE_TOOLS = {
    "codex_code_review": "codex",
    "codex_ask": "codex",
    "codex_write": "codex",
    "claude_code_review": "claude",
    "claude_ask": "claude",
    "claude_code_write": "claude",
}


class _ExpandedTools(dict[str, Tool]):
    """Expanded tools plus their optional catalog provider identity."""

    def __init__(self) -> None:
        super().__init__()
        self.provider_ids: dict[str, str] = {}
        self.web_cache_dbs: dict[str, Any] = {}

#: Substrings that mark a tool as mutating / side-effecting. When
#: ``read_only=True`` (the default) any tool whose name contains one of
#: these is dropped from the served surface with a logged warning.
#:
#: This is a **secondary** guard, not the authoritative one: a tool's name
#: cannot fully classify its effect (e.g. ``regime_load_from_datahub`` and
#: ``regime_generate_plots`` mutate the depot yet match nothing here). The
#: real gate is provider-level configuration — ``default_providers()``
#: constructs every provider read-only (``RegimeTools()`` with
#: ``allow_write=False`` never even *emits* its writers; ``DataHubTools()``
#: omits the refresh writers). The patterns below are the coarse net that
#: still trips on the obvious writers if a write-enabled provider is passed
#: to ``build_server(read_only=True)`` by mistake. Kept conservative so it
#: never drops a real reader (the shipped ``datahub_get_*`` /
#: ``statistical_*`` / ``regime_*`` readers match none of these), and
#: overridable per call via ``unsafe_patterns=``.
UNSAFE_TOOL_PATTERNS: tuple[str, ...] = (
    "_send",
    "_write",
    "_delete",
    "_register",
    "_ensure_",
    "_refresh",
    "_persist",
    "_save",
    "save_",
    "_export_",
    "_fit",
    "_init_db",
    "optimizer_run",
    "optimizer_backtest",
    "optimizer_create",
    "tree_estimate",
    "tree_backtest",
    "_create_draft",
    "-specialist",
    # Not writers (both coding runtimes are configured read-only), but each
    # call spends a real model turn — same reason "-specialist" is here: an
    # LLM-driven tool has no place on the default, deterministic surface.
    # Covers codex_code_review / codex_ask / codex_review_changes and the
    # Claude Code twins.
    "codex_",
    "claude_code_review",
    "claude_ask",
    # Starts local or cloud coding agents that write code, and polls/lands cloud
    # jobs: status and result included, since a cloud poll can land a finished job.
    "code_bridge_",
    # The writers of the ``pr`` provider: fix jobs, publication, applying and landing.
    "pr_navigate",
    "pr_update",
    "bridge_publish",
    "bridge_apply",
    # The writers of the ``fleet`` provider: ticket decisions and job cancellation.
    "bridge_approve",
    "bridge_reject",
    "bridge_cancel",
    "bridge_cloud_sync",
    "bridge_resync",
    "dispatch_start",
    "dispatch_stop",
    # Session-name curation: changes what a name resumes (and so which
    # conversation a later call continues). ``code_sessions_list`` is a reader.
    "code_sessions_bind",
    "code_sessions_rename",
    "code_sessions_forget",
    # Closes a project task (claims, accepts and closes a verification) --
    # never on a read-only surface, whichever provider instance carries it.
    "projects_close_task",
    "projects_complete_todo",
    "projects_edit_task",
    "projects_mark_landed",
    "tasks_claim",
    "tasks_complete",
    "tasks_route_clear",
    "approvals_decide",
    # Writes the lessons store the dispatcher feeds into later task prompts.
    "lessons_record",
)


def is_unsafe_tool_name(name: str, patterns: Iterable[str] = UNSAFE_TOOL_PATTERNS) -> bool:
    """Return whether ``name`` matches a server unsafe-tool pattern."""

    lowered = name.lower()
    return any(p in lowered for p in patterns)


def expand_tools(
    providers: Sequence[Any],
    *,
    read_only: bool = True,
    unsafe_patterns: Iterable[str] = UNSAFE_TOOL_PATTERNS,
) -> dict[str, Tool]:
    """Expand ``providers`` into a ``name -> Tool`` map, isolating failures.

    Each item may be a :class:`lazybridge.Tool`, a plain callable, an Agent,
    or a ``ToolProvider`` (anything with ``as_tools()``). Providers are
    expanded **independently**: if one raises on expansion — typically an
    ``ImportError`` because its optional extra is not installed (e.g.
    ``RegimeTools`` without ``lazystats[regimes]``) — it is skipped with a
    warning and the rest still load. This is what lets a bare
    ``pip install "lazytoolkit[mcp] @ git+https://github.com/selvaz/LazyTools.git"`` serve datahub + statistical while
    regimes/web light up only once their extras are present.

    On a name collision the last registration wins (with a warning),
    mirroring ``build_tool_map(collision_policy="replace")``.
    """
    patterns = tuple(unsafe_patterns)
    result = _ExpandedTools()
    for provider in providers:
        label = getattr(provider, "name", None) or type(provider).__name__
        try:
            if getattr(provider, "_is_lazy_tool_provider", False):
                tools = list(provider.as_tools())
            elif isinstance(provider, Tool):
                tools = [provider]
            elif getattr(provider, "_is_lazy_agent", False):
                tools = [Tool.wrap(provider)]  # agents carry their own name
            elif callable(provider):
                # Plain function: the Tool constructor defaults the name to
                # ``func.__name__``. (``Tool.wrap`` *requires* an explicit
                # name for callables and would raise here, silently dropping
                # the function via the except below.)
                tools = [Tool(provider)]
            else:
                raise TypeError(f"cannot expose {type(provider).__name__!r} as a tool")
        except Exception as exc:
            logger.warning("Skipping tool provider %s: %s", label, exc)
            continue

        for tool in tools:
            if read_only and is_unsafe_tool_name(tool.name, patterns):
                logger.warning(
                    "read_only: dropping mutating tool %r (matched unsafe pattern). Pass read_only=False to expose it.",
                    tool.name,
                )
                continue
            if tool.name in result:
                logger.warning("Tool name collision on %r — keeping the later registration.", tool.name)
            result[tool.name] = tool
            provider_id = getattr(provider, "_lazytools_mcp_provider_id", None)
            if isinstance(provider_id, str):
                result.provider_ids[tool.name] = provider_id
                if provider_id == "web":
                    result.web_cache_dbs[tool.name] = getattr(provider, "_lazytools_web_cache_db", None)
            else:
                result.provider_ids.pop(tool.name, None)
    return result


def _json_safe(value: Any) -> Any:
    """Replace non-finite numeric values and pandas NA without optional imports."""
    if isinstance(value, Integral) and not isinstance(value, (int, bool)):
        # NumPy (and other) integer scalars: keep them exact. float() would
        # round values above 2**53 and change counts or identifiers.
        return int(value)
    if isinstance(value, Real) and not isinstance(value, (int, bool)):
        return float(value) if math.isfinite(value) else None
    pandas = sys.modules.get("pandas")
    if pandas is not None and value is pandas.NA:
        return None
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _json_default(obj: Any) -> Any:
    """Best-effort JSON coercion for connector return values.

    Handles pydantic models, dataclasses, and the ``AnalysisResult`` /
    envelope-ish objects the analysis tools return, falling back to
    ``str`` for unknown objects. Coerced containers are sanitized too.
    """
    for meth in ("model_dump", "to_dict", "dict", "_asdict"):
        fn = getattr(obj, meth, None)
        if callable(fn):
            try:
                return _json_safe(fn())
            except Exception:
                pass
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return _json_safe(dataclasses.asdict(obj))
    return str(obj)


def _strict_json_text(text: str) -> str:
    """Re-emit a JSON object/array string as strict JSON; leave anything else alone.

    ``json.loads`` accepts the non-standard ``NaN``/``Infinity`` tokens that
    ``json.dumps`` emits by default, so a provider's pre-serialized payload is
    parsed, sanitized and dumped again with ``allow_nan=False``. Text that is
    not a JSON container (prose, Markdown, a bare number) is returned as is.
    """
    stripped = text.lstrip()
    if not stripped.startswith(("{", "[")):
        return text
    try:
        parsed = json.loads(text)
    except ValueError:
        return text
    if not isinstance(parsed, (dict, list)):
        return text
    if "NaN" not in text and "Infinity" not in text:
        return text  # already strict: keep the provider's own formatting
    return json.dumps(_json_safe(parsed), default=_json_default, ensure_ascii=False, indent=2, allow_nan=False)


def result_to_text(result: Any) -> str:
    """Serialize a tool's return value to a single text payload for MCP.

    Plain strings pass through untouched; a string that is a JSON object or
    array (many providers return pre-serialized JSON) is re-emitted as strict
    JSON; bytes are decoded as UTF-8; everything else is rendered as strict
    JSON. Non-finite floats and pandas NA become null, including inside
    model/dataclass conversions and JSON serializers. Serialization errors
    propagate to the MCP error handler.
    """
    if result is None:
        return "null"
    if isinstance(result, str):
        return _strict_json_text(result)
    if isinstance(result, (bytes, bytearray)):
        try:
            return bytes(result).decode("utf-8")
        except Exception:
            return repr(bytes(result))

    dump_json = getattr(result, "model_dump_json", None)
    if callable(dump_json):
        try:
            result = json.loads(dump_json())
        except Exception:
            pass

    to_json = getattr(result, "to_json", None)
    if callable(to_json):
        try:
            value = to_json()
            result = json.loads(value) if isinstance(value, str) else value
        except Exception:
            pass

    return json.dumps(_json_safe(result), default=_json_default, ensure_ascii=False, indent=2, allow_nan=False)


def build_server(
    providers: Sequence[Any],
    *,
    name: str = "lazytools",
    version: str | None = None,
    read_only: bool = True,
    unsafe_patterns: Iterable[str] = UNSAFE_TOOL_PATTERNS,
    instructions: str | None = None,
    code_task_resolver: CodeTaskResolver | None = None,
    notify_approvals: bool = False,
) -> Server:
    """Build a low-level MCP :class:`~mcp.server.lowlevel.Server` for ``providers``.

    The returned server has two handlers wired:

    * ``list_tools`` → one MCP ``Tool`` per expanded LazyBridge tool, with
      ``inputSchema`` taken verbatim from ``tool.definition().parameters``;
    * ``call_tool`` → ``await tool.run(**arguments)``, the return value
      serialized via :func:`result_to_text`. Tool errors are returned as
      MCP error results (``isError=True``) instead of crashing the session.

    With ``notify_approvals``, each client session is also sent new approval
    tickets as notifications, when the server serves ``bridge_events``, is not
    read-only and is not task-scoped.

    Requires the ``mcp`` extra (``pip install "lazytoolkit[mcp] @ git+https://github.com/selvaz/LazyTools.git"``).
    """
    try:
        import mcp.types as types
        from mcp.server.lowlevel import Server
    except ImportError as exc:  # pragma: no cover - exercised without the extra
        raise ImportError(
            'lazytools.mcp_server requires the MCP SDK: pip install "lazytoolkit[mcp] @ git+https://github.com/selvaz/LazyTools.git"'
        ) from exc

    tool_map = expand_tools(providers, read_only=read_only, unsafe_patterns=unsafe_patterns)
    logger.info("LazyTools MCP server exposing %d tool(s): %s", len(tool_map), ", ".join(sorted(tool_map)))

    listed = _mcp_tool_models(types, tool_map)

    def list_tools(request: Any) -> list[Any]:
        allowed = visible_tools(tool_map, code_task_resolver, request)
        return [tool for tool in listed if tool.name in allowed]

    async def call_tool(request: Any, tool_name: str, arguments: dict[str, Any] | None) -> list[Any]:
        def check_visible() -> None:
            tool = tool_map.get(tool_name)
            if tool is None or not _scoped_tools({tool_name: tool}):
                raise PolicyDenied(tool_name, f"Tool {tool_name!r} is unavailable in the authenticated task context.")

        if code_task_resolver is not None:
            task = code_task_resolver(request)
            if task is None:
                raise PolicyDenied(tool_name, "An authenticated MCP task context is required.")
            with task_scope(task):
                check_visible()
                return await _call_tool_content(types, tool_map, tool_name, arguments)
        if current_policy_context() is not None:
            check_visible()
        return await _call_tool_content(types, tool_map, tool_name, arguments)

    # Tickets are a fleet-wide view: never pushed to a read-only or task-scoped server's clients.
    events_tool = tool_map.get("bridge_events")
    if not notify_approvals or read_only or code_task_resolver is not None or current_policy_context() is not None:
        events_tool = None

    # SDK 2 dropped the decorator registration API. ``getattr`` keeps the
    # SDK 1 branch from being type-checked against a SDK 2 ``Server``.
    if _mcp_is_v2():
        server_v2 = _build_server_v2(
            Server,
            types,
            name=name,
            version=version,
            instructions=instructions,
            list_tools=list_tools,
            call_tool=call_tool,
        )
        if events_tool is not None:
            _approval_notifications.register(server_v2, events_tool, sdk2=True)
        return server_v2

    # SDK 1 treats a missing version as "use the mcp package version".
    # ``""`` is falsy there, and it is the type SDK 2's constructor requires,
    # so the same call type-checks against either installed SDK.
    server: Server = Server(name, version=version or "", instructions=instructions)

    def request() -> Any:
        try:
            return cast(Any, server).request_context.request
        except LookupError:  # handler invoked directly, outside a transport
            return None

    async def _list_tools() -> list[Any]:
        return list_tools(request())

    async def _call_tool(tool_name: str, arguments: dict[str, Any]) -> list[Any]:
        # SDK 1's decorator turns a raised exception into an ``isError``
        # result. Let it propagate so that behaviour is unchanged.
        return await call_tool(request(), tool_name, arguments)

    # Names are strings so this stays valid when type-checking against SDK 2,
    # whose ``Server`` no longer has these decorator methods.
    _decorate(server, "list_tools", _list_tools)
    _decorate(server, "call_tool", _call_tool)
    if events_tool is not None:
        _approval_notifications.register(server, events_tool, sdk2=False)
    return server


def _decorate(server: Any, method: str, handler: Any) -> None:
    """Register an SDK 1 decorator handler (``list_tools`` / ``call_tool``)."""
    getattr(server, method)()(handler)


def _mcp_is_v2() -> bool:
    """True when the installed official SDK is 2.x or newer."""
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as dist_version

    try:
        return int(dist_version("mcp").split(".", 1)[0]) >= 2
    except (PackageNotFoundError, ValueError):  # pragma: no cover - injected stubs
        return False


def _mcp_tool_models(types: Any, tool_map: dict[str, Tool]) -> list[Any]:
    """One MCP ``Tool`` per LazyBridge tool.

    ``inputSchema=`` is the wire name. SDK 2 accepts it as an alias for
    ``input_schema``; SDK 1 uses it as the field name. The schema itself is
    passed through unchanged.
    """
    listed: list[Any] = []
    provider_ids = getattr(tool_map, "provider_ids", {})
    web_cache_dbs = getattr(tool_map, "web_cache_dbs", {})
    for tool in tool_map.values():
        definition = tool.definition()
        provider_id = provider_ids.get(tool.name)
        if tool.name in CODE_ACCESS:
            # Submit has read admission because the requested job profile is
            # checked at invocation, but it can still launch a writer.
            read_only = (
                CODE_ACCESS[tool.name] == "read"
                and tool.name != "code_bridge_submit"
                and tool.policy_grant == "read"
                and getattr(tool, "_lazytools_code_root", None) is not None
            )
        elif provider_id is not None:
            # Imported here to retain the server/catalog import boundary:
            # catalog uses is_unsafe_tool_name as its shared write rule.
            from lazytools.mcp_server.catalog import tool_metadata

            read_only = (
                tool_metadata(provider_id, tool, web_cache_db=web_cache_dbs.get(tool.name))["access"]
                == "read"
            )
        else:
            # Providers handed directly to build_server have no catalog
            # identity, so their effects are unknown: never claim read-only.
            # Use default_providers for exact catalog classification.
            read_only = False
        annotation_kwargs: dict[str, Any] = {
            "title": definition.name.replace("_", " ").strip().title(),
            "readOnlyHint": read_only,
        }
        if not read_only:
            annotation_kwargs["destructiveHint"] = True
        listed.append(
            types.Tool(
                name=definition.name,
                description=definition.description or "",
                inputSchema=definition.parameters,
                annotations=types.ToolAnnotations(**annotation_kwargs),
            )
        )
    return listed


def visible_tools(
    tool_map: dict[str, Tool],
    code_task_resolver: CodeTaskResolver | None = None,
    request: Any = None,
) -> dict[str, Tool]:
    """The subset of ``tool_map`` that ``tools/list`` serves to ``request``."""
    if code_task_resolver is None:
        if current_policy_context() is None:
            return tool_map
        return _scoped_tools(tool_map)
    task = code_task_resolver(request)
    if task is None:
        return {}
    try:
        with task_scope(task):
            return _scoped_tools(tool_map)
    except PolicyError:
        return {}


def _scoped_tools(tool_map: dict[str, Tool]) -> dict[str, Tool]:
    allowed = {}
    for name, tool in tool_map.items():
        if name not in CODE_ACCESS or tool.policy_grant != CODE_ACCESS[name]:
            continue
        root = getattr(tool, "_lazytools_code_root", None)
        if root is None:
            continue
        if name == "codex_review_changes":  # Core 1.9.0 cannot qualify native review.
            continue
        try:
            policy = authorize(name)
            if policy is not None:
                if root.is_relative_to(policy.folder):
                    cwd = root
                elif policy.folder.is_relative_to(root):
                    cwd = policy.folder
                else:
                    continue
                if name in _NATIVE_CODE_TOOLS:
                    local_launch(name, _NATIVE_CODE_TOOLS[name], cwd, discovery=True)
        except (ValueError, OSError, ImportError):
            continue
        allowed[name] = tool
    return allowed


async def _call_tool_content(
    types: Any,
    tool_map: dict[str, Tool],
    tool_name: str,
    arguments: dict[str, Any] | None,
) -> list[Any]:
    tool = tool_map.get(tool_name)
    if tool is None:
        return [types.TextContent(type="text", text=f"Unknown tool: {tool_name!r}")]
    result = await tool.run(**(arguments or {}))
    return [types.TextContent(type="text", text=result_to_text(result))]


def _build_server_v2(
    server_cls: Any,
    types: Any,
    *,
    name: str,
    version: str | None,
    instructions: str | None,
    list_tools: Any,
    call_tool: Any,
) -> Any:
    """SDK 2 low-level server: handlers are constructor arguments.

    The decorator no longer catches tool exceptions and turns them into
    ``isError`` results, so this handler does that itself. A protocol-level
    failure would otherwise hide the message from the calling model.
    """

    async def _on_list_tools(ctx: Any, _params: Any) -> Any:
        return types.ListToolsResult(tools=list_tools(getattr(ctx, "request", None)))

    async def _on_call_tool(ctx: Any, params: Any) -> Any:
        try:
            content = await call_tool(getattr(ctx, "request", None), params.name, params.arguments)
        except Exception as exc:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=str(exc))],
                is_error=True,
            )
        return types.CallToolResult(content=content)

    # ``version`` is a plain str on SDK 2 (empty when the caller omitted it).
    return server_cls(
        name,
        version=version or "",
        instructions=instructions,
        on_list_tools=_on_list_tools,
        on_call_tool=_on_call_tool,
    )


async def serve_stdio(server: Server) -> None:
    """Run ``server`` over stdio until the client disconnects.

    This is the transport Claude Desktop / Claude Code launch: the host
    spawns the process and speaks JSON-RPC over its stdin/stdout.
    """
    from mcp.server.stdio import stdio_server

    init_options = server.create_initialization_options()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, init_options)


def http_app(
    server: Server,
    *,
    path: str = "/mcp",
    json_response: bool = False,
    allowed_hosts: Sequence[str] | None = None,
    allowed_origins: Sequence[str] | None = None,
):
    """A Starlette app serving ``server`` over MCP's Streamable HTTP transport.

    Why this exists alongside ``serve_stdio``: a stdio server's lifetime is
    the client's. The host spawns it, so the tool list is fixed at spawn and
    picking up a changed tool means restarting the *client*. Worse, a stdio
    server that exits is not restarted -- Claude Code reconnects HTTP and SSE
    servers automatically (five attempts, exponential backoff from one
    second) but states plainly that "stdio servers are local processes and
    are not reconnected automatically".

    Over HTTP the process is independent of the client, and a reconnect
    performs a fresh ``initialize`` + ``tools/list``. So a tool change is
    picked up by restarting this process -- seconds -- rather than the
    editor, and no in-process module reloading is involved, which is the part
    that would have been fragile: re-importing a package to pick up new tool
    definitions leaves stale references behind, while a new process cannot.

    Returned rather than run, so a caller can mount it, wrap it, or test it
    without a live port.

    ``allowed_hosts``/``allowed_origins`` drive DNS-rebinding protection, and
    are not optional hardening. The SDK turns that protection OFF when a
    transport is constructed without security settings -- ``"If not
    specified, disable DNS rebinding protection by default for backwards
    compatibility"`` -- and a bare loopback bind is not a defence: any page
    open in a browser on this machine can POST to 127.0.0.1, and with
    ``--allow-unsafe`` these tools write production databases and send
    messages. Origin is validated when present and absent Origin is allowed,
    which is what lets a native client through while a cross-origin browser
    request is refused.
    """
    import contextlib

    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.applications import Starlette
    from starlette.routing import Mount

    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(allowed_hosts or []),
        allowed_origins=list(allowed_origins or []),
    )
    manager = StreamableHTTPSessionManager(app=server, json_response=json_response, security_settings=security)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        # The manager's own task group. It is single-use by contract -- the
        # instance cannot be reused once this exits -- which is another
        # reason a code change restarts the process rather than rebuilding
        # the server in place.
        async with manager.run():
            yield

    # Both spellings mount the transport directly. Left to Starlette's own
    # slash handling, a request to "/mcp" is answered with a 307 to "/mcp/"
    # BEFORE the mounted app runs, so the Host check never sees it and the
    # redirect's Location echoes back whatever Host the caller sent. That is
    # not a bypass -- a rebound name still meets 421 on the redirected
    # request -- but it spends a round trip and reflects an attacker's host,
    # neither of which a server that only ever answers one path needs to do.
    return Starlette(
        routes=[
            Mount(path, app=manager.handle_request),
            Mount(path + "/", app=manager.handle_request),
        ],
        lifespan=lifespan,
    )


def serve_http(
    server: Server,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    path: str = "/mcp",
    json_response: bool = False,
    allowed_hosts: Sequence[str] | None = None,
    allowed_origins: Sequence[str] | None = None,
) -> None:
    """Serve ``server`` over Streamable HTTP until interrupted.

    Binds to loopback by default: these tools read (and with
    ``--allow-unsafe`` write) local production databases, so the default must
    not be reachable from the network.

    ``allowed_hosts`` defaults to the address actually bound, plus the
    ``localhost`` spelling of it, since a client may use either. Anything
    else is refused with 421 -- which is the point: a Host header this server
    did not expect is how a rebound DNS name reaches a loopback socket.
    """
    import uvicorn

    if allowed_hosts is None:
        allowed_hosts = [f"{host}:{port}", f"localhost:{port}"]
        if host == "127.0.0.1":
            allowed_hosts.append(f"[::1]:{port}")

    uvicorn.run(
        http_app(
            server,
            path=path,
            json_response=json_response,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
        ),
        host=host,
        port=port,
        log_level="info",
    )
