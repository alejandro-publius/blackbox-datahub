"""Routes the investigator's DataHub read tools through the official DataHub MCP
Server (`uvx mcp-server-datahub`), making BlackBox itself a real MCP client of
DataHub's agent surface. Falls back to the direct GraphQL client on any failure,
so MCP enriches the integration without becoming a single point of failure.

The bridge owns a dedicated asyncio loop in a daemon thread; sync callers use
`call_tool(name, args)`.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import json
import os
import tempfile
import threading
from typing import Any

from ..config import settings

_START_TIMEOUT = 60
_CALL_TIMEOUT = 45
_READ_TOOLS = frozenset({"search", "get_entities", "get_lineage"})


def _server_parameters(cwd: str):
    """Pass only connection and runtime settings to the DataHub reader."""
    from mcp import StdioServerParameters

    env = {
        name: os.environ[name]
        for name in (
            "PATH", "HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR", "LANG",
            "SYSTEMROOT", "UV_CACHE_DIR", "UV_OFFLINE", "SSL_CERT_FILE",
        )
        if name in os.environ
    }
    env["DATAHUB_GMS_URL"] = settings.datahub_gms_url
    if settings.datahub_gms_token:
        env["DATAHUB_GMS_TOKEN"] = settings.datahub_gms_token
    env["TOOLS_IS_MUTATION_ENABLED"] = "false"
    return StdioServerParameters(
        command="uvx",
        args=["--no-config", "--from", "mcp-server-datahub==0.8.0", "mcp-server-datahub"],
        cwd=cwd,
        env=env,
    )


class McpBridge:
    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._session = None
        self._owner: asyncio.Task | None = None
        self._tools: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._failed: str | None = None

    # ---------------------------------------------------------------- lifecycle

    def ensure_started(self) -> bool:
        with self._lock:
            if self._failed is not None:
                return False
            if self._session is not None:
                return True
            ready = threading.Event()
            self._thread = threading.Thread(
                target=self._worker, args=(ready,), daemon=True, name="datahub-mcp-bridge"
            )
            self._thread.start()
            if not ready.wait(_START_TIMEOUT):
                self._failed = "DataHub MCP startup timed out"
                self._cancel_owner()
            return self._failed is None and self._session is not None

    def _worker(self, ready: threading.Event) -> None:
        try:
            asyncio.run(self._serve(ready))
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self._failed = f"{type(exc).__name__}: {exc}"
        finally:
            self._session = None
            self._tools = {}
            ready.set()

    async def _serve(self, ready: threading.Event) -> None:
        from contextlib import AsyncExitStack

        self._loop = asyncio.get_running_loop()
        self._owner = asyncio.current_task()
        if self._failed:
            return
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client

        async with AsyncExitStack() as stack:
            # Avoid implicit project .env loading by the tool and its dependencies.
            cwd = stack.enter_context(tempfile.TemporaryDirectory(prefix="blackbox-mcp-"))
            params = _server_parameters(cwd)
            read, write = await stack.enter_async_context(stdio_client(params))
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            listed = await session.list_tools()
            self._tools = {t.name: t for t in listed.tools if t.name in _READ_TOOLS}
            self._session = session
            ready.set()
            # Enter and exit both AnyIO contexts on their original task.
            await asyncio.Event().wait()

    def _cancel_owner(self) -> None:
        if self._loop and self._owner:
            with contextlib.suppress(RuntimeError):  # loop already closed
                self._loop.call_soon_threadsafe(self._owner.cancel)

    def close(self) -> None:
        with self._lock:
            if self._thread:
                self._cancel_owner()
                self._thread.join(timeout=5)
                if self._thread.is_alive():
                    self._failed = "MCP reader did not shut down cleanly"
                    return
            self._thread = self._loop = self._owner = None
            self._failed = None

    # ------------------------------------------------------------------- calls

    @property
    def available(self) -> bool:
        return self.ensure_started()

    @property
    def failure(self) -> str | None:
        return self._failed

    def tool_names(self) -> list[str]:
        return sorted(self._tools)

    def call_tool(self, name: str, args: dict[str, Any]) -> Any:
        if name not in _READ_TOOLS:
            raise ValueError(f"Unsupported DataHub read tool: {name}")
        if not self.ensure_started():
            raise RuntimeError(f"MCP bridge unavailable: {self._failed}")
        fut = asyncio.run_coroutine_threadsafe(
            self._session.call_tool(name, args), self._loop
        )
        try:
            result = fut.result(timeout=_CALL_TIMEOUT)
        except TimeoutError:
            fut.cancel()
            raise
        if getattr(result, "is_error", False):
            raise RuntimeError(f"DataHub MCP tool {name} returned an error")
        if isinstance(getattr(result, "structured_content", None), dict):
            data = result.structured_content
            # MCP wraps a non-object return (e.g. a list of entities).
            return data["result"] if set(data) == {"result"} else data
        text = _content_to_text(result)
        try:
            return json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return text


def _content_to_text(result: Any) -> str:
    parts = []
    for block in getattr(result, "content", []) or []:
        if getattr(block, "type", "") == "text":
            parts.append(block.text)
    return "\n".join(parts)


bridge = McpBridge()
atexit.register(bridge.close)
