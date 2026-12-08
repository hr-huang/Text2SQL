"""A synchronous bridge from the existing Repair Agent to the MCP stdio client."""

from contextlib import asynccontextmanager, contextmanager, ExitStack
from datetime import timedelta
from functools import partial
import os
from pathlib import Path
import sys

import anyio
from anyio.from_thread import BlockingPortal, start_blocking_portal
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError

from app.core.errors import ServiceError
from app.core.run_scope import time_left, tool_span

ROOT = Path(__file__).resolve().parents[2]
EXPECTED_TOOLS = {"get_schema", "execute_readonly_sql"}


def _server_parameters() -> StdioServerParameters:
    config = {key: str(Path(os.environ[key]).resolve())
              for key in ("TEXT2SQL_DB_PATH", "TEXT2SQL_CATALOG_PATH") if os.environ.get(key)}
    if "TEXT2SQL_SQL_TIMEOUT" in os.environ:
        config["TEXT2SQL_SQL_TIMEOUT"] = os.environ["TEXT2SQL_SQL_TIMEOUT"]
    return StdioServerParameters(
        command=sys.executable, args=["-m", "app.mcp.server"], cwd=ROOT,
        env={**config, "PYTHONUTF8": "1"},
    )


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, BaseExceptionGroup):
        return any(_is_timeout(child) for child in exc.exceptions)
    return isinstance(exc, TimeoutError) or isinstance(exc, McpError) and exc.error.code == 408


def _transport_error(exc: Exception) -> ServiceError:
    if _is_timeout(exc):
        return ServiceError("TOOL_TIMEOUT", "本地 MCP 工具响应超时。")
    return ServiceError("TOOL_UNAVAILABLE", "无法连接本地 MCP 工具。")


@asynccontextmanager
async def _session(server: StdioServerParameters, timeout: float):
    async with stdio_client(server) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=timeout)) as session:
            with anyio.fail_after(timeout):
                await session.initialize()
                listed = await session.list_tools()
            yield session, {tool.name for tool in listed.tools}


class MCPClient:
    def __init__(self, portal: BlockingPortal, session: ClientSession, tools: set[str], timeout: float):
        self._portal = portal
        self._session = session
        self.tools = tools
        self._timeout = timeout

    def call(self, name: str, args: dict) -> dict:
        if name not in self.tools:
            return {"success": False, "error_code": "INVALID_ARGUMENT", "error": "未知工具。"}
        with tool_span(f"mcp.{name}", transport="stdio") as trace:
            try:
                reply = self._portal.call(partial(
                    self._session.call_tool, name, args,
                    read_timeout_seconds=timedelta(seconds=time_left(self._timeout)),
                ))
            except ServiceError:
                raise
            except Exception as exc:
                raise _transport_error(exc) from None
            if reply.isError:
                result = {"success": False, "error_code": "INVALID_ARGUMENT", "error": "MCP 工具参数无效。"}
            elif not isinstance(reply.structuredContent, dict):
                raise ServiceError("TOOL_UNAVAILABLE", "MCP 工具未返回可识别的结构化结果。")
            else:
                result = reply.structuredContent
            trace.update(error_type=result.get("error_code"), row_count=result.get("row_count"))
            return result


@contextmanager
def connect_tools(server: StdioServerParameters | None = None, *, timeout: float | None = None):
    timeout = float(os.getenv("TEXT2SQL_MCP_TIMEOUT", "12")) if timeout is None else timeout
    with ExitStack() as stack:
        try:
            portal = stack.enter_context(start_blocking_portal())
            session, tools = stack.enter_context(portal.wrap_async_context_manager(_session(
                server or _server_parameters(), time_left(timeout)
            )))
        except ServiceError:
            raise
        except Exception as exc:
            raise _transport_error(exc) from None
        if not EXPECTED_TOOLS <= tools:
            raise ServiceError("TOOL_UNAVAILABLE", "本地 MCP 未提供所需工具。")
        yield MCPClient(portal, session, tools, timeout)
