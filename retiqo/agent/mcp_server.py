# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""
What Claude starts: an MCP server on standard input and output. It holds no key and no connection. It hands each call to
the running agent, and starts that if necessary.
"""
import asyncio
import json
import sys

from retiqo import __version__
from retiqo.agent.member import Refused
from retiqo.agent.profile import Profile, ProfileError
from retiqo.agent.service import NotRunning, ask, make_sure_it_runs
from retiqo.agent.tools import Tools, instructions


async def serve(profile: Profile) -> None:
    try:
        import mcp_types as types
        from mcp.server.lowlevel import Server
        from mcp.server.stdio import stdio_server
    except ImportError:
        raise ProfileError('This needs the "agent" extra and Python 3.11 or later: pip install "retiqo[agent]"') from None

    view = profile.view()
    offered = [types.Tool.model_validate(t) for t in Tools(view).list]
    client = ""

    async def list_tools(ctx, params):
        return types.ListToolsResult(tools=offered)

    async def call_tool(ctx, params):
        try:
            for attempt in range(2):
                await make_sure_it_runs(profile)
                try:
                    result = await ask(profile, "call", tool=params.name, arguments=params.arguments or {}, client=client)
                    break
                except NotRunning:
                    if attempt:
                        raise
            return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(result, indent=1, ensure_ascii=False))])
        except NotRunning:
            text = "The agent on this computer stopped. Look with overview whether this happened."
        except (Refused, ProfileError) as exc:
            text = str(exc)
        except asyncio.TimeoutError:
            text = "The agent did not answer in time. Look with overview whether this happened."
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)], isError=True)

    server = Server(f"retiqo-{profile.name}", version=__version__, instructions=instructions(view, profile.settings),
                    on_list_tools=list_tools, on_call_tool=call_tool)
    try:
        await make_sure_it_runs(profile)  # so that it is connected when the first call comes
    except ProfileError as exc:
        print(exc, file=sys.stderr)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())
