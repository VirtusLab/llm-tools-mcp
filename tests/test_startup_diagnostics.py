import asyncio
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import socket
import sys
import threading

import httpx
import pytest

from llm_tools_mcp.mcp_client import McpClient
from llm_tools_mcp.mcp_config import McpConfig

HEALTHY_STDIO_SERVER_SCRIPT = """
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("healthy")

@mcp.tool()
def ping() -> str:
    return "pong"

mcp.run(transport="stdio")
"""


def unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def local_auth_error_server():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _handle(self):
            if self.path.startswith("/redir/"):
                suffix = self.path.split("?", 1)[0].removeprefix("/redir")
                self.send_response(307)
                self.send_header("Location", f"/v2{suffix}?token=redirect-secret")
                self.end_headers()
            else:
                self.send_response(401)
                self.end_headers()

        def do_GET(self):
            self._handle()

        def do_POST(self):
            self._handle()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def make_client(tmp_path, servers: dict) -> McpClient:
    return McpClient(
        McpConfig.for_json_content(json.dumps({"mcpServers": servers})).with_log_path(
            tmp_path / "mcp.log"
        )
    )


def leaf_exceptions(error):
    children = getattr(error, "exceptions", ())
    if not children:
        return [error]
    return [leaf for child in children for leaf in leaf_exceptions(child)]


@pytest.fixture(autouse=True)
def no_full_errors(monkeypatch):
    monkeypatch.delenv("LLM_TOOLS_MCP_FULL_ERRORS", raising=False)


async def test_mistyped_command_is_reported_and_skipped(tmp_path, capsys):
    client = make_client(
        tmp_path,
        {
            "typo": {
                "command": "llm-tools-mcp-no-such-command",
                "args": ["--token", "arg-secret"],
                "env": {"API_KEY": "env-secret"},
            }
        },
    )

    tools = await client.get_all_tools()

    assert tools == {"typo": []}
    err = capsys.readouterr().err
    assert "Failed to start the 'typo' MCP server" in err
    assert "'llm-tools-mcp-no-such-command'" in err
    assert "not found" in err
    assert "'command'" in err
    assert "arg-secret" not in err
    assert "env-secret" not in err
    assert "Traceback" not in err


@pytest.mark.parametrize("path", ["/mcp", "/sse"])
async def test_unreachable_url_is_reported_and_skipped(tmp_path, capsys, path):
    port = unused_local_port()
    url = f"http://user:url-secret@127.0.0.1:{port}{path}?token=query-secret"
    client = make_client(tmp_path, {"remote": {"url": url}})

    tools = await asyncio.wait_for(client.get_all_tools(), 30)

    assert tools == {"remote": []}
    err = capsys.readouterr().err
    assert "Failed to start the 'remote' MCP server" in err
    assert f"http://127.0.0.1:{port}{path}" in err
    assert "ConnectError" in err
    assert "'url'" in err
    assert "url-secret" not in err
    assert "query-secret" not in err


@pytest.mark.parametrize("path", ["/mcp", "/sse"])
async def test_http_401_redacts_normalized_url_secrets(
    tmp_path, capsys, local_auth_error_server, path
):
    port = local_auth_error_server
    url = f"http://user:url-secret@LOCALHOST:{port}/401{path}?token=query-secret"
    client = make_client(tmp_path, {"remote": {"url": url}})

    tools = await asyncio.wait_for(client.get_all_tools(), 30)

    assert tools == {"remote": []}
    err = capsys.readouterr().err
    assert "Failed to start the 'remote' MCP server" in err
    assert "HTTPStatusError" in err
    assert f"http://localhost:{port}/401{path}" in err
    assert "url-secret" not in err
    assert "query-secret" not in err


@pytest.mark.parametrize("path", ["/mcp", "/sse"])
async def test_http_redirect_redacts_redirected_url_secrets(
    tmp_path, capsys, local_auth_error_server, path
):
    port = local_auth_error_server
    url = f"http://user:url-secret@127.0.0.1:{port}/redir{path}?token=query-secret"
    client = make_client(tmp_path, {"remote": {"url": url}})

    tools = await asyncio.wait_for(client.get_all_tools(), 30)

    assert tools == {"remote": []}
    err = capsys.readouterr().err
    assert "Failed to start the 'remote' MCP server" in err
    assert "HTTPStatusError" in err
    assert f"http://127.0.0.1:{port}/v2{path}" in err
    assert "url-secret" not in err
    assert "query-secret" not in err
    assert "redirect-secret" not in err


@pytest.mark.parametrize("full_errors", [False, True])
async def test_nested_cause_http_status_error_redacts_secrets(
    tmp_path, capsys, monkeypatch, full_errors
):
    if full_errors:
        monkeypatch.setenv("LLM_TOOLS_MCP_FULL_ERRORS", "1")
    redirected_url = "http://user:nested-pass@127.0.0.1:9999/v2/mcp?token=nested-secret"
    request = httpx.Request("POST", redirected_url)
    response = httpx.Response(401, request=request)
    http_error = httpx.HTTPStatusError(
        f"Client error '401 Unauthorized' for url '{redirected_url}'",
        request=request,
        response=response,
    )

    class _NestedGroup(Exception):
        def __init__(self, message: str, exceptions: list[BaseException]):
            super().__init__(message)
            self.exceptions = tuple(exceptions)

    @asynccontextmanager
    async def failing_transport(*args, **kwargs):
        try:
            raise RuntimeError(f"handshake failed ({http_error})") from http_error
        except RuntimeError as wrapped:
            raise _NestedGroup("startup failed", [wrapped]) from http_error
        yield  # pragma: no cover

    monkeypatch.setattr(
        "llm_tools_mcp.mcp_client.streamablehttp_client", failing_transport
    )
    client = make_client(
        tmp_path,
        {
            "remote": {
                "url": "HTTP://user:orig-pass@LOCALHOST:9999/mcp?token=orig-secret"
            }
        },
    )

    tools = await client.get_all_tools()

    assert tools == {"remote": []}
    err = capsys.readouterr().err
    assert "http://127.0.0.1:9999/v2/mcp" in err
    assert "nested-pass" not in err
    assert "nested-secret" not in err
    assert "orig-pass" not in err
    assert "orig-secret" not in err
    if full_errors:
        assert "Traceback" in err


async def test_broken_server_does_not_hide_healthy_server(tmp_path, capsys):
    client = make_client(
        tmp_path,
        {
            "typo": {"command": "llm-tools-mcp-no-such-command"},
            "dies": {"command": sys.executable, "args": ["-c", "raise SystemExit(1)"]},
            "healthy": {
                "command": sys.executable,
                "args": ["-c", HEALTHY_STDIO_SERVER_SCRIPT],
            },
        },
    )

    tools = await asyncio.wait_for(client.get_all_tools(), 30)

    assert tools["typo"] == []
    assert tools["dies"] == []
    assert [tool.name for tool in tools["healthy"]] == ["ping"]
    result = await asyncio.wait_for(client.call_tool("healthy", "ping"), 30)
    assert "pong" in result
    err = capsys.readouterr().err
    assert "'typo'" in err
    assert "'dies'" in err


async def test_call_tool_on_unstartable_server_returns_error(tmp_path, capsys):
    client = make_client(tmp_path, {"typo": {"command": "llm-tools-mcp-no-such-cmd"}})

    result = await client.call_tool("typo", "some_tool")

    assert result == "Error: Failed to call tool some_tool from MCP server typo"
    assert "llm-tools-mcp-no-such-cmd" in capsys.readouterr().err


async def test_full_errors_prints_traceback(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("LLM_TOOLS_MCP_FULL_ERRORS", "1")
    client = make_client(tmp_path, {"typo": {"command": "llm-tools-mcp-no-such-cmd"}})

    await client.get_all_tools()

    assert "Traceback" in capsys.readouterr().err


async def test_error_after_session_start_is_not_swallowed(tmp_path, capsys):
    client = make_client(
        tmp_path, {"dies": {"command": sys.executable, "args": ["-c", "pass"]}}
    )

    error = RuntimeError("body failed")
    with pytest.raises(BaseException) as raised:
        async with client._client_session("dies"):
            raise error

    assert leaf_exceptions(raised.value) == [error]
    assert "Failed to start" not in capsys.readouterr().err


async def test_cancellation_during_startup_propagates(tmp_path, monkeypatch):
    @asynccontextmanager
    async def cancelled_transport(*args, **kwargs):
        raise asyncio.CancelledError()
        yield  # pragma: no cover

    monkeypatch.setattr("llm_tools_mcp.mcp_client.stdio_client", cancelled_transport)
    client = make_client(tmp_path, {"s": {"command": "anything"}})

    with pytest.raises(asyncio.CancelledError):
        await client.get_tools_for("s")
