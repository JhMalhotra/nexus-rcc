"""
MCP client wrapper: manages the topology/telemetry/incidents MCP servers as
subprocesses and exposes a simple async call_tool(server, tool, args) API
for the LangGraph orchestrator. This is the vendor-agnostic tool layer --
the orchestrator code never imports topology_sim or TopologyIndex directly;
it only knows "there is an MCP server called 'topology' with a tool called
'get_common_dependencies'".
"""
from __future__ import annotations
import os
import json
import asyncio
from contextlib import AsyncExitStack

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

_HERE = os.path.dirname(os.path.abspath(__file__))

SERVER_SCRIPTS = {
    "topology": os.path.join(_HERE, "mcp_servers", "topology_server.py"),
    "telemetry": os.path.join(_HERE, "mcp_servers", "telemetry_server.py"),
    "incidents": os.path.join(_HERE, "mcp_servers", "incidents_server.py"),
}


class MCPToolHub:
    """
    Opens persistent stdio sessions to all three MCP servers so a multi-step
    LangGraph investigation doesn't pay subprocess-spawn cost on every tool
    call. Use as an async context manager.
    """

    def __init__(self):
        self._stack = AsyncExitStack()
        self._sessions: dict[str, ClientSession] = {}

    async def __aenter__(self) -> "MCPToolHub":
        await self._stack.__aenter__()
        for name, script in SERVER_SCRIPTS.items():
            params = StdioServerParameters(command="python3", args=[script])
            read, write = await self._stack.enter_async_context(stdio_client(params))
            session = await self._stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            self._sessions[name] = session
        return self

    async def __aexit__(self, *exc):
        await self._stack.__aexit__(*exc)

    async def call(self, server: str, tool: str, arguments: dict) -> dict:
        if server not in self._sessions:
            return {"error": f"unknown MCP server '{server}'"}
        session = self._sessions[server]
        result = await session.call_tool(tool, arguments)
        text = result.content[0].text if result.content else "{}"
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"raw": text}

    async def list_tools(self, server: str) -> list[str]:
        session = self._sessions[server]
        tools = await session.list_tools()
        return [t.name for t in tools.tools]


async def _self_test():
    async with MCPToolHub() as hub:
        for server in SERVER_SCRIPTS:
            names = await hub.list_tools(server)
            print(f"[{server}] tools: {names}")

        r1 = await hub.call("topology", "get_common_dependencies",
                             {"element_ids": ["GNB-03-CELL-1", "GNB-03-CELL-2"]})
        print("topology.get_common_dependencies ->", r1)

        r2 = await hub.call("incidents", "search_incidents",
                             {"query_text": "transport link flap cell unavailable",
                              "alarm_codes": ["LINK-FLAP", "CELL-UNAVAILABLE"]})
        print("incidents.search_incidents ->", json.dumps(r2, indent=2)[:500])

        r3 = await hub.call("telemetry", "detect_anomaly",
                             {"element_id": "GNB-03", "metric": "packet_loss_pct"})
        print("telemetry.detect_anomaly ->", r3)


if __name__ == "__main__":
    asyncio.run(_self_test())
