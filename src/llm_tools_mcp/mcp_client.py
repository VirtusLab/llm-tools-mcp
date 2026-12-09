from llm_tools_mcp.mcp_config import McpConfig, SseServerConfig, StdioServerConfig
from llm_tools_mcp.mcp_config import HttpServerConfig
import sys

from mcp import (
    ClientSession,
    ListToolsResult,
    StdioServerParameters,
    Tool,
    stdio_client,
)
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamablehttp_client


import datetime
import os
import re
import traceback
import uuid
from collections.abc import Iterable
from contextlib import asynccontextmanager
from typing import TextIO
from urllib.parse import urlsplit, urlunsplit

_URL_RE = re.compile(r"(?:https?|wss?)://[^\s'\"<>]+", re.IGNORECASE)


def _leaf_exceptions(error: BaseException) -> list[BaseException]:
    children = getattr(error, "exceptions", None)
    if not children:
        return [error]
    return [leaf for child in children for leaf in _leaf_exceptions(child)]


def _iter_exceptions(error: BaseException) -> list[BaseException]:
    seen: set[int] = set()
    result: list[BaseException] = []
    stack: list[BaseException] = [error]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        result.append(current)
        children = getattr(current, "exceptions", None)
        if children:
            stack.extend(reversed(children))
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)
    return result


def _redact_url(url: str) -> str:
    """Drop credentials, query and fragment, which may contain secrets."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        netloc = f"[{host}]" if ":" in host else host
        if parts.port is not None:
            netloc = f"{netloc}:{parts.port}"
    except ValueError:
        return "<unparseable url>"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _collect_exception_urls(
    error: BaseException, extra_urls: Iterable[str] = ()
) -> list[str]:
    urls = {url for url in extra_urls if url}
    for exc in _iter_exceptions(error):
        request = getattr(exc, "request", None)
        request_url = getattr(request, "url", None)
        if request_url is not None:
            urls.add(str(request_url))
        response = getattr(exc, "response", None)
        if response is not None:
            response_url = getattr(response, "url", None)
            if response_url is not None:
                urls.add(str(response_url))
            response_req = getattr(response, "request", None)
            response_req_url = getattr(response_req, "url", None)
            if response_req_url is not None:
                urls.add(str(response_req_url))
            for hist in getattr(response, "history", ()) or ():
                hist_url = getattr(hist, "url", None)
                if hist_url is not None:
                    urls.add(str(hist_url))
                hist_req = getattr(hist, "request", None)
                hist_req_url = getattr(hist_req, "url", None)
                if hist_req_url is not None:
                    urls.add(str(hist_req_url))
    return sorted(urls, key=len, reverse=True)


def _redact_urls_in_text(text: str, known_urls: Iterable[str] = ()) -> str:
    for url in known_urls:
        if url:
            text = text.replace(url, _redact_url(url))

    def _replace_match(match: re.Match[str]) -> str:
        raw = match.group(0)
        suffix = ""
        while raw:
            last = raw[-1]
            if last == ")" and raw.count("(") < raw.count(")"):
                raw = raw[:-1]
                suffix = last + suffix
            elif last == "]" and raw.count("[") < raw.count("]"):
                raw = raw[:-1]
                suffix = last + suffix
            elif last in ".,;:" and "?" not in raw and "#" not in raw:
                raw = raw[:-1]
                suffix = last + suffix
            else:
                break
        return _redact_url(raw) + suffix

    return _URL_RE.sub(_replace_match, text)


class McpClient:
    def __init__(self, config: McpConfig):
        self.config = config

    @asynccontextmanager
    async def _client_session_with_logging(self, name, read, write):
        async with ClientSession(read, write) as session:
            try:
                await session.initialize()
                yield session
            except Exception as e:
                print(
                    f"Warning: Failed to connect to the '{name}' MCP server: {e}",
                    file=sys.stderr,
                )
                print(
                    f"Tools from '{name}' will be unavailable (run with LLM_TOOLS_MCP_FULL_ERRORS=1) or see logs: {self.config.log_path}",
                    file=sys.stderr,
                )
                if os.environ.get("LLM_TOOLS_MCP_FULL_ERRORS", None):
                    print(traceback.format_exc(), file=sys.stderr)
                yield None

    @asynccontextmanager
    async def _client_session(self, name: str):
        server_config = self.config.get().mcpServers.get(name)
        if not server_config:
            raise ValueError(f"There is no such MCP server: {name}")
        started = False
        try:
            async with self._open_client_session(name, server_config) as session:
                started = True
                yield session
        except Exception as e:
            # Errors raised after the session was handed to the caller belong
            # to the caller; only transport startup failures are reported here.
            if started:
                raise
            self._report_startup_failure(name, server_config, e)
            yield None

    def _report_startup_failure(self, name: str, server_config, error: Exception):
        causes = "; ".join(
            f"{type(leaf).__name__}: {leaf}" for leaf in _leaf_exceptions(error)
        )
        extra_urls: tuple[str, ...] = ()
        if isinstance(server_config, StdioServerConfig):
            target = f"command '{server_config.command}'"
            if any(isinstance(e, FileNotFoundError) for e in _leaf_exceptions(error)):
                hint = (
                    f"command '{server_config.command}' was not found; "
                    f"check the 'command' field of '{name}' in mcp.json or your PATH"
                )
            else:
                hint = f"check the 'command' and 'args' fields of '{name}' in mcp.json"
        else:
            extra_urls = (server_config.url,)
            target = f"url '{_redact_url(server_config.url)}'"
            hint = f"check the 'url' field of '{name}' in mcp.json and that the server is running"
        known_urls = _collect_exception_urls(error, extra_urls)
        causes = _redact_urls_in_text(causes, known_urls)
        print(
            f"Warning: Failed to start the '{name}' MCP server ({target}): {causes}",
            file=sys.stderr,
        )
        print(
            f"Hint: {hint}. Tools from '{name}' will be unavailable "
            "(run with LLM_TOOLS_MCP_FULL_ERRORS=1 for details)",
            file=sys.stderr,
        )
        if os.environ.get("LLM_TOOLS_MCP_FULL_ERRORS", None):
            tb_text = "".join(
                traceback.format_exception(type(error), error, error.__traceback__)
            )
            print(_redact_urls_in_text(tb_text, known_urls), file=sys.stderr)

    @asynccontextmanager
    async def _open_client_session(self, name: str, server_config):
        if isinstance(server_config, SseServerConfig):
            async with sse_client(server_config.url) as (read, write):
                async with self._client_session_with_logging(
                    name, read, write
                ) as session:
                    yield session
        elif isinstance(server_config, HttpServerConfig):
            async with streamablehttp_client(server_config.url) as (read, write, _):
                async with self._client_session_with_logging(
                    name, read, write
                ) as session:
                    yield session
        elif isinstance(server_config, StdioServerConfig):
            params = StdioServerParameters(
                command=server_config.command,
                args=server_config.args or [],
                env=server_config.env,
            )
            log_file = self._log_file_for_session(name)
            async with stdio_client(params, errlog=log_file) as (read, write):
                async with self._client_session_with_logging(
                    name, read, write
                ) as session:
                    yield session
        else:
            raise ValueError(f"Unknown server config type: {type(server_config)}")

    def _log_file_for_session(self, name: str) -> TextIO:
        log_file = (
            self.config.log_path.parent
            / "logs"
            / f"{name}-{uuid.uuid4()}-{datetime.datetime.now().strftime('%Y-%m-%d-%H-%M-%S')}.log"
        )
        log_file.parent.mkdir(parents=True, exist_ok=True)
        return open(log_file, "w")

    async def get_tools_for(self, name: str) -> ListToolsResult:
        async with self._client_session(name) as session:
            if session is None:
                return ListToolsResult(tools=[])
            return await session.list_tools()

    async def get_all_tools(self) -> dict[str, list[Tool]]:
        tools_for_server: dict[str, list[Tool]] = dict()
        for server_name in self.config.get().mcpServers.keys():
            tools = await self.get_tools_for(server_name)
            tools_for_server[server_name] = tools.tools
        return tools_for_server

    async def call_tool(self, server_name: str, name: str, /, **kwargs):
        async with self._client_session(server_name) as session:
            if session is None:
                return (
                    f"Error: Failed to call tool {name} from MCP server {server_name}"
                )
            tool_result = await session.call_tool(name, kwargs)
            return str(tool_result.content)
